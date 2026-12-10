"""钉钉开放平台合法过渡传输实现（支持令牌单飞刷新、单次重试、HMAC 加签与卡片降级）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import httpx

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecisionInput,
    HealthState,
    HealthStatus,
    HttpResponseData,
    SafeHttpClient,
    handle_challenge_request,
    verify_timestamp_window,
)
from .config import (
    DEFAULT_DINGTALK_ALLOWED_HOSTS,
    DingTalkConfig,
    TransportMode,
    validate_outbound_base_url,
)
from .models import (
    CallbackParseOutcome,
    InboundEventKind,
    ParsedCallbackEvent,
    TransportApprovalResult,
    TransportSendResult,
)
from .redaction import (
    build_sanitized_error,
    install_xiaodou_log_filter,
    redact_xiaodou_text,
    register_xiaodou_log_secret,
)
from .transport import XiaodouTransport

_LOGGER = logging.getLogger(__name__)

_DINGTALK_TOKEN_PATH = "/v1.0/oauth2/accessToken"
_DINGTALK_MESSAGE_PATH = "/v1.0/robot/groupMessages/send"
_DINGTALK_APPROVAL_NOTIFY_PATH = "/v1.0/robot/approvals/notify"

_DINGTALK_EXPIRED_CODES: frozenset[str] = frozenset(
    {
        "InvalidAuthentication",
        "invalidAccessToken",
        "40014",
        "42001",
        "40001",
    }
)
_DINGTALK_INVALID_CLIENT_CODES: frozenset[str] = frozenset(
    {
        "invalidClient",
        "invalidAppKey",
        "invalidAppSecret",
        "40002",
        "40013",
    }
)


def _get_header_ci(headers: Mapping[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for key, val in headers.items():
        if key.lower() == target_lower:
            return val
    return None


def _is_dingtalk_expired(code_val: Any, msg: str) -> bool:
    code_str = str(code_val) if code_val is not None else ""
    if code_str in _DINGTALK_EXPIRED_CODES:
        return True
    low = msg.lower()
    return (
        "expired" in low
        or "invalidauthentication" in low
        or "accesstoken" in low
        or "过期" in msg
    )


def _normalize_dingtalk_timestamp_seconds(ts_raw: str) -> int:
    stripped = ts_raw.strip()
    if not stripped.isdigit():
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "钉钉回调 timestamp 必须为非负整数",
            http_status=400,
        )
    ts_int = int(stripped)
    # 钉钉开放平台通常下发 13 位毫秒级时间戳
    if len(stripped) >= 13:
        return ts_int // 1000
    return ts_int


def _coerce_scalar_text(value: Any) -> tuple[bool, str]:
    """仅接受非空或空标量字符串/数字，拒绝 dict/list/bool 等非预期嵌套结构。"""
    if value is None:
        return True, ""
    if isinstance(value, bool):
        return False, ""
    if isinstance(value, str):
        return True, value.strip()
    if isinstance(value, (int, float)):
        return True, str(value).strip()
    return False, ""


class DingTalkTransport(XiaodouTransport):
    """钉钉开放平台合法过渡桥接传输器。"""

    def __init__(
        self,
        config: DingTalkConfig,
        *,
        timeout_s: float = 10.0,
        timestamp_tolerance_seconds: int = 300,
        extra_allowed_hosts: Sequence[str] = (),
        http_transport: httpx.AsyncBaseTransport | None = None,
        http_client: SafeHttpClient | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._timestamp_tolerance_seconds = timestamp_tolerance_seconds
        self._clock = clock or time.time
        merged_allowed = tuple(extra_allowed_hosts) + tuple(config.allowed_hosts)
        self._base_url = validate_outbound_base_url(
            config.base_url,
            default_hosts=DEFAULT_DINGTALK_ALLOWED_HOSTS,
            extra_allowed_hosts=merged_allowed,
        )
        self._owns_client = http_client is None
        self._http = http_client or SafeHttpClient(
            base_url=self._base_url,
            timeout_s=timeout_s,
            max_retries=0,
            follow_redirects=False,
            transport=http_transport,
            sleep_fn=sleep_fn,
        )
        self._refresh_lock = asyncio.Lock()
        self._cached_token: str | None = config.access_token
        self._token_expires_at: float = float("inf") if config.access_token else 0.0
        self._last_token_ttl: float = 7200.0
        self._token_generation: int = 1 if config.access_token else 0
        self._runtime_secrets: set[str] = set(config.collect_secrets())
        install_xiaodou_log_filter(self._runtime_secrets)
        self.approval_notices: list[dict[str, Any]] = []
        self.cancelled_tasks: list[str] = []

    @property
    def platform_name(self) -> str:
        return TransportMode.DINGTALK.value

    def _secrets(self) -> tuple[str, ...]:
        return tuple(self._runtime_secrets)

    def _remember_secret(self, secret: str | None) -> None:
        if isinstance(secret, str) and len(secret) >= 4:
            self._runtime_secrets.add(secret)
            register_xiaodou_log_secret(secret)

    def is_configured(self) -> bool:
        return self._config.is_configured()

    async def check_health(self) -> HealthStatus:
        started = time.monotonic()
        if not self.is_configured():
            elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round(elapsed_ms, 3),
                detail="钉钉开放平台过渡通道凭据未配置（需提供 app_key/app_secret 或有效令牌）",
            )
        try:
            await self.ensure_access_token()
        except AdapterError as exc:
            elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            safe_detail = redact_xiaodou_text(exc.message, extra_secrets=self._secrets())
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=round(elapsed_ms, 3),
                detail=safe_detail[:512],
            )
        elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=round(elapsed_ms, 3),
            detail="钉钉开放平台过渡通道就绪",
        )

    def _is_token_fresh(self) -> bool:
        if not self._cached_token:
            return False
        if self._token_expires_at == float("inf"):
            return True
        # 自适应刷新提前量，避免短有效期令牌（如 expireIn <= 30s）击穿单飞锁
        margin = min(30.0, max(0.2, self._last_token_ttl * 0.2))
        return self._clock() + margin < self._token_expires_at

    async def _get_token_with_generation(self) -> tuple[str, int]:
        token = await self.ensure_access_token()
        return token, self._token_generation

    def _parse_json_response(self, response: HttpResponseData) -> Any:
        sanitized_err: AdapterError | None = None
        try:
            return response.json()
        except AdapterError as exc:
            sanitized_err = build_sanitized_error(
                exc.code,
                exc.message,
                extra_secrets=self._secrets(),
                retryable=exc.retryable,
                upstream_status=exc.upstream_status,
                http_status=exc.http_status,
                cause=exc,
            )
        assert sanitized_err is not None
        raise sanitized_err from sanitized_err.cause

    async def ensure_access_token(
        self,
        *,
        force_refresh: bool = False,
        failed_generation: int | None = None,
    ) -> str:
        if not self.is_configured():
            raise build_sanitized_error(
                AdapterErrorCode.AUTH_INVALID,
                "钉钉通道凭据未配置，无法获取 accessToken",
                extra_secrets=self._secrets(),
                retryable=False,
            )

        if not force_refresh and self._is_token_fresh():
            assert self._cached_token is not None
            return self._cached_token

        async with self._refresh_lock:
            if not force_refresh and self._is_token_fresh():
                assert self._cached_token is not None
                return self._cached_token

            if (
                force_refresh
                and failed_generation is not None
                and self._token_generation != failed_generation
                and self._is_token_fresh()
            ):
                assert self._cached_token is not None
                return self._cached_token

            if not (self._config.app_key and self._config.app_secret):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_EXPIRED,
                    "钉钉静态访问令牌已失效且未配置 app_key 与 app_secret 自动刷新",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )

            self._cached_token = None
            self._token_expires_at = 0.0

            sanitized_err: AdapterError | None = None
            try:
                response = await self._http.post(
                    _DINGTALK_TOKEN_PATH,
                    json={
                        "appKey": self._config.app_key,
                        "appSecret": self._config.app_secret,
                    },
                )
            except AdapterError as exc:
                mapped_code = exc.code
                if exc.upstream_status in (401, 403):
                    mapped_code = (
                        AdapterErrorCode.AUTH_EXPIRED
                        if "expired" in exc.message.lower() or "过期" in exc.message
                        else AdapterErrorCode.AUTH_INVALID
                    )
                sanitized_err = build_sanitized_error(
                    mapped_code,
                    f"钉钉获取 accessToken 失败: {exc.message}",
                    extra_secrets=self._secrets(),
                    retryable=False if mapped_code in {
                        AdapterErrorCode.AUTH_INVALID,
                        AdapterErrorCode.AUTH_EXPIRED,
                    } else exc.retryable,
                    retry_after_ms=exc.retry_after_ms,
                    upstream_status=exc.upstream_status,
                    http_status=exc.http_status,
                    cause=exc,
                )
            if sanitized_err is not None:
                raise sanitized_err from sanitized_err.cause

            data = self._parse_json_response(response)
            if not isinstance(data, Mapping):
                raise build_sanitized_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "钉钉令牌接口响应体格式异常，非 JSON 对象",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            err_code_raw = data.get("code")
            if err_code_raw is None:
                err_code_raw = data.get("errcode")
            err_msg = str(data.get("message") or data.get("errmsg") or "")
            if err_code_raw not in (None, 0, "0"):
                code_str = str(err_code_raw)
                mapped = (
                    AdapterErrorCode.AUTH_EXPIRED
                    if _is_dingtalk_expired(code_str, err_msg)
                    and code_str not in _DINGTALK_INVALID_CLIENT_CODES
                    else AdapterErrorCode.AUTH_INVALID
                )
                raise build_sanitized_error(
                    mapped,
                    f"钉钉令牌刷新被拒绝 (code={code_str}): {err_msg}",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    upstream_status=response.status_code,
                    http_status=401,
                )

            token_val = data.get("accessToken") or data.get("access_token")
            if not isinstance(token_val, str) or not token_val.strip():
                raise build_sanitized_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "钉钉令牌接口响应缺少有效的 accessToken",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            expire_raw = data.get("expireIn") or data.get("expires_in") or 7200
            try:
                expire_s = max(1.0, float(expire_raw))
            except (TypeError, ValueError):
                expire_s = 7200.0

            self._remember_secret(token_val)
            self._cached_token = token_val
            self._last_token_ttl = expire_s
            self._token_expires_at = self._clock() + expire_s
            self._token_generation += 1
            return token_val

    async def send_message(
        self,
        *,
        session_id: str,
        text: str,
        task_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> TransportSendResult:
        if not self.is_configured():
            raise build_sanitized_error(
                AdapterErrorCode.AUTH_INVALID,
                "钉钉通道凭据未配置，拒绝发送外部消息",
                extra_secrets=self._secrets(),
                retryable=False,
            )

        target_conv = self._config.open_conversation_id or session_id
        robot_code = self._config.robot_code or self._config.app_key or "botbod-xiaodou"
        payload = {
            "robotCode": robot_code,
            "openConversationId": target_conv,
            "msgKey": "sampleText",
            "msgParam": json.dumps({"content": text}, ensure_ascii=False),
        }

        retried = False
        for attempt in range(2):
            token, gen = await self._get_token_with_generation()
            headers = {"x-acs-dingtalk-access-token": token}
            sanitized_send_err: AdapterError | None = None
            should_retry_auth = False
            try:
                response: HttpResponseData = await self._http.post(
                    _DINGTALK_MESSAGE_PATH,
                    headers=headers,
                    json=payload,
                )
            except AdapterError as exc:
                is_auth_failure = exc.upstream_status == 401 or exc.code in {
                    AdapterErrorCode.AUTH_INVALID,
                    AdapterErrorCode.AUTH_EXPIRED,
                }
                if attempt == 0 and is_auth_failure:
                    should_retry_auth = True
                else:
                    final_code = (
                        AdapterErrorCode.AUTH_EXPIRED
                        if (
                            is_auth_failure
                            and ("expired" in exc.message.lower() or "过期" in exc.message)
                        )
                        else exc.code
                    )
                    sanitized_send_err = build_sanitized_error(
                        final_code,
                        f"钉钉消息发送失败: {exc.message}",
                        extra_secrets=self._secrets(),
                        retryable=False if is_auth_failure else exc.retryable,
                        retry_after_ms=exc.retry_after_ms,
                        upstream_status=exc.upstream_status,
                        http_status=exc.http_status,
                        cause=exc,
                    )
            if should_retry_auth:
                retried = True
                await self.ensure_access_token(
                    force_refresh=True,
                    failed_generation=gen,
                )
                continue
            if sanitized_send_err is not None:
                raise sanitized_send_err from sanitized_send_err.cause

            resp_data = self._parse_json_response(response)
            if not isinstance(resp_data, Mapping):
                raise build_sanitized_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "钉钉消息接口返回非对象 JSON",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            err_code_raw = resp_data.get("code")
            if err_code_raw is None:
                err_code_raw = resp_data.get("errcode")
            err_msg = str(resp_data.get("message") or resp_data.get("errmsg") or "")
            if err_code_raw in (None, 0, "0"):
                msg_id = resp_data.get("processQueryKey") or resp_data.get("messageId")
                return TransportSendResult(
                    accepted=True,
                    external_message_id=str(msg_id) if msg_id else None,
                    platform=self.platform_name,
                    retried_after_refresh=retried,
                )

            if _is_dingtalk_expired(err_code_raw, err_msg):
                if attempt == 0:
                    retried = True
                    await self.ensure_access_token(
                        force_refresh=True,
                        failed_generation=gen,
                    )
                    continue
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_EXPIRED,
                    f"钉钉业务接口令牌过期且重试后仍失效 (code={err_code_raw}): {err_msg}",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    upstream_status=response.status_code,
                    http_status=401,
                )

            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"钉钉消息接口返回业务错误 (code={err_code_raw}): {err_msg}",
                extra_secrets=self._secrets(),
                retryable=False,
                upstream_status=response.status_code,
            )

        raise build_sanitized_error(  # pragma: no cover
            AdapterErrorCode.AUTH_EXPIRED,
            "钉钉消息发送鉴权失败",
            extra_secrets=self._secrets(),
            retryable=False,
        )

    async def send_approval_decision(
        self,
        *,
        approval_id: str,
        decision: ApprovalDecisionInput,
        aborted_outbound: bool,
        task_id: str | None = None,
    ) -> TransportApprovalResult:
        # 严格禁止调用业务消息发送端点 _DINGTALK_MESSAGE_PATH；仅登记并尝试独立审批状态端点
        notice_payload = {
            "approval_id": approval_id,
            "interaction_id": decision.interaction_id,
            "decision": str(decision.decision),
            "source": str(decision.source),
            "aborted_outbound": aborted_outbound,
            "task_id": task_id,
            "platform": self.platform_name,
        }
        self.approval_notices.append(notice_payload)

        delivered = False
        if self.is_configured():
            try:
                token = await self.ensure_access_token()
                await self._http.post(
                    _DINGTALK_APPROVAL_NOTIFY_PATH,
                    headers={"x-acs-dingtalk-access-token": token},
                    json=notice_payload,
                )
                delivered = True
            except AdapterError as exc:
                if exc.upstream_status not in (404, 405, 501):
                    safe_err = redact_xiaodou_text(exc.message, extra_secrets=self._secrets())
                    _LOGGER.warning(
                        "钉钉独立审批状态通知失败 (approval_id=%s, status=%s): %s",
                        approval_id,
                        exc.upstream_status,
                        safe_err,
                    )
            except Exception as exc:
                safe_err = redact_xiaodou_text(str(exc), extra_secrets=self._secrets())
                _LOGGER.warning(
                    "钉钉独立审批状态通知发生未知异常 (approval_id=%s): %s",
                    approval_id,
                    safe_err,
                )

        return TransportApprovalResult(
            delivered=delivered,
            platform=self.platform_name,
            aborted_outbound=aborted_outbound,
            notice_id=f"dingtalk-approval-{approval_id}",
        )

    async def cancel_task(self, *, task_id: str) -> bool:
        self.cancelled_tasks.append(task_id)
        return True

    def _verify_inbound_auth(
        self,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        now: int | None,
    ) -> None:
        signing_secret = (
            self._config.signing_secret
            if isinstance(self._config.signing_secret, str) and self._config.signing_secret.strip()
            else None
        )
        verification_token = (
            self._config.verification_token
            if isinstance(self._config.verification_token, str)
            and self._config.verification_token.strip()
            else None
        )

        # 零入站鉴权凭据默认安全闭锁，禁止放行任何未经认证的伪造回调
        if signing_secret is None and verification_token is None:
            raise build_sanitized_error(
                AdapterErrorCode.AUTH_INVALID,
                "钉钉未配置任何入站鉴权凭据，安全闭锁拒绝未授权回调",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=401,
                upstream_status=401,
            )

        is_challenge_req = (
            payload.get("type") in {"url_verification", "check_url"}
            or payload.get("EventType") == "check_url"
        )
        must_verify_signature = bool(
            signing_secret is not None
            and (not is_challenge_req or verification_token is None)
        )

        if must_verify_signature:
            assert signing_secret is not None
            ts_raw = (
                _get_header_ci(headers, "timestamp")
                or _get_header_ci(headers, "x-dingtalk-timestamp")
            )
            sign_raw = (
                _get_header_ci(headers, "sign")
                or _get_header_ci(headers, "x-dingtalk-sign")
            )
            if not ts_raw or not sign_raw:
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "钉钉回调缺少 timestamp 或 sign 请求头",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )
            ts_seconds = _normalize_dingtalk_timestamp_seconds(ts_raw)
            verify_timestamp_window(
                ts_seconds,
                tolerance_seconds=self._timestamp_tolerance_seconds,
                now=now,
            )
            string_to_sign = f"{ts_raw.strip()}\n{signing_secret}"
            digest = hmac.new(
                signing_secret.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                hashlib.sha256,
            ).digest()
            expected_sign = base64.b64encode(digest).decode("utf-8")
            if not hmac.compare_digest(sign_raw.strip(), expected_sign):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "钉钉回调 HMAC-SHA256 签名校验失败",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )

        if verification_token is not None:
            actual_token = payload.get("token") or _get_header_ci(
                headers, "x-dingtalk-verification-token"
            )
            if is_challenge_req or signing_secret is None:
                if not isinstance(actual_token, str) or not hmac.compare_digest(
                    actual_token.encode("utf-8"),
                    verification_token.encode("utf-8"),
                ):
                    raise build_sanitized_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "钉钉回调 verification_token 校验失败",
                        extra_secrets=self._secrets(),
                        retryable=False,
                        http_status=401,
                        upstream_status=401,
                    )
            elif actual_token is not None and (
                not isinstance(actual_token, str)
                or not hmac.compare_digest(
                    actual_token.encode("utf-8"),
                    verification_token.encode("utf-8"),
                )
            ):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "钉钉回调携带的 verification_token 与配置不匹配",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )

    def _parse_interactive_card(
        self,
        *,
        event_id: str,
        session_id: str,
        raw_card: Any,
        task_id: str | None,
    ) -> ParsedCallbackEvent:
        card_obj: Any = raw_card
        if isinstance(raw_card, str):
            try:
                card_obj = json.loads(raw_card)
            except json.JSONDecodeError as exc:
                return ParsedCallbackEvent(
                    event_id=event_id,
                    session_id=session_id,
                    kind=InboundEventKind.CARD_DEGRADED,
                    text=f"钉钉交互卡片格式损坏，无法解析 JSON（{exc.msg}）",
                    raw_error_reason=f"json_decode_error: {exc.msg}",
                    task_id=task_id,
                )

        if not isinstance(card_obj, Mapping):
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="钉钉交互卡片结构无效：期望 JSON 对象",
                raw_error_reason="card_payload_not_mapping",
                task_id=task_id,
            )

        title = ""
        raw_title = card_obj.get("title")
        if raw_title is not None:
            ok, coerced = _coerce_scalar_text(raw_title)
            if not ok:
                return ParsedCallbackEvent(
                    event_id=event_id,
                    session_id=session_id,
                    kind=InboundEventKind.CARD_DEGRADED,
                    text="钉钉交互卡片标题结构无效：包含非预期嵌套字段，已降级为文本提示",
                    raw_error_reason="card_invalid_title_structure",
                    task_id=task_id,
                )
            title = coerced

        header_val = card_obj.get("header")
        if not title and header_val is not None:
            if not isinstance(header_val, Mapping):
                return ParsedCallbackEvent(
                    event_id=event_id,
                    session_id=session_id,
                    kind=InboundEventKind.CARD_DEGRADED,
                    text="钉钉交互卡片头部结构无效，已降级为文本提示",
                    raw_error_reason="card_invalid_header_structure",
                    task_id=task_id,
                )
            hdr_title = header_val.get("title")
            if hdr_title is not None:
                if isinstance(hdr_title, Mapping):
                    if "content" not in hdr_title or hdr_title.get("content") is None:
                        ok, coerced = False, ""
                    else:
                        ok, coerced = _coerce_scalar_text(hdr_title.get("content"))
                else:
                    ok, coerced = _coerce_scalar_text(hdr_title)
                if not ok:
                    return ParsedCallbackEvent(
                        event_id=event_id,
                        session_id=session_id,
                        kind=InboundEventKind.CARD_DEGRADED,
                        text="钉钉交互卡片标题结构无效：包含非预期嵌套字段，已降级为文本提示",
                        raw_error_reason="card_invalid_title_structure",
                        task_id=task_id,
                    )
                title = coerced

        body_parts: list[str] = []
        for field_name in ("text", "body", "markdown", "content"):
            val = card_obj.get(field_name)
            if val is not None:
                ok, coerced = _coerce_scalar_text(val)
                if not ok:
                    return ParsedCallbackEvent(
                        event_id=event_id,
                        session_id=session_id,
                        kind=InboundEventKind.CARD_DEGRADED,
                        text="钉钉交互卡片正文结构无效：包含非预期嵌套字段，已降级为文本提示",
                        raw_error_reason="card_invalid_body_structure",
                        task_id=task_id,
                    )
                if coerced:
                    body_parts.append(coerced)

        param_map = card_obj.get("cardParamMap")
        if param_map is not None:
            if not isinstance(param_map, Mapping):
                return ParsedCallbackEvent(
                    event_id=event_id,
                    session_id=session_id,
                    kind=InboundEventKind.CARD_DEGRADED,
                    text="钉钉交互卡片参数表结构无效，已降级为文本提示",
                    raw_error_reason="card_invalid_param_map",
                    task_id=task_id,
                )
            for k, v in param_map.items():
                if v is not None:
                    ok, coerced = _coerce_scalar_text(v)
                    if not ok:
                        return ParsedCallbackEvent(
                            event_id=event_id,
                            session_id=session_id,
                            kind=InboundEventKind.CARD_DEGRADED,
                            text="钉钉交互卡片参数值包含非预期嵌套字段，已降级为文本提示",
                            raw_error_reason="card_invalid_param_value",
                            task_id=task_id,
                        )
                    if coerced:
                        body_parts.append(f"{k}: {coerced}")

        if not title and not body_parts:
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="钉钉交互卡片结构残缺：缺少标题与正文字段",
                raw_error_reason="card_missing_title_and_body",
                task_id=task_id,
            )

        raw_cid = card_obj.get("cardInstanceId")
        if raw_cid is None:
            raw_cid = card_obj.get("card_id")
        id_ok, coerced_cid = _coerce_scalar_text(raw_cid)
        card_id = (coerced_cid if id_ok and coerced_cid else event_id)[:64]
        final_title = (title or "钉钉交互卡片")[:128]
        final_body = "\n".join(body_parts).strip() or final_title
        return ParsedCallbackEvent(
            event_id=event_id,
            session_id=session_id,
            kind=InboundEventKind.INTERACTIVE_CARD,
            text=final_body,
            card_id=card_id,
            card_title=final_title,
            card_body=final_body,
            task_id=task_id,
            metadata={"platform": self.platform_name},
        )

    async def verify_and_parse_callback(
        self,
        *,
        headers: Mapping[str, str],
        body: bytes | str,
        now: int | None = None,
    ) -> CallbackParseOutcome:
        raw_bytes = body.encode("utf-8") if isinstance(body, str) else body
        payload: Any = None
        parse_err: AdapterError | None = None
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            parse_err = build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"钉钉回调载荷 JSON 解析失败: {exc}",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=400,
                cause=exc,
            )
        if parse_err is not None:
            raise parse_err from parse_err.cause

        if not isinstance(payload, Mapping):
            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "钉钉回调载荷必须为 JSON 对象",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=400,
            )

        self._verify_inbound_auth(headers, payload, now)

        # 兼容钉钉 url_verification 与 check_url 握手校验
        challenge_resp = handle_challenge_request(
            payload,
            expected_token=self._config.verification_token,
            challenge_types=frozenset({"url_verification", "check_url"}),
        )
        if challenge_resp is not None:
            return CallbackParseOutcome(
                is_challenge=True,
                challenge_response=challenge_resp,
            )
        if payload.get("EventType") == "check_url":
            challenge_val = payload.get("challenge") or "success"
            return CallbackParseOutcome(
                is_challenge=True,
                challenge_response={"challenge": challenge_val},
            )

        raw_event_id = (
            _get_header_ci(headers, "eventId")
            or payload.get("eventId")
            or payload.get("msgId")
            or payload.get("event_id")
        )
        if not isinstance(raw_event_id, str) or not raw_event_id.strip():
            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "钉钉回调事件缺少唯一 eventId / msgId 标识",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=400,
            )
        event_id = raw_event_id.strip()

        session_id = str(
            payload.get("conversationId")
            or payload.get("openConversationId")
            or self._config.open_conversation_id
            or "dingtalk-default"
        )[:128]
        task_id_raw = payload.get("task_id")
        task_id = str(task_id_raw)[:128] if task_id_raw else None

        msg_type = str(payload.get("msgtype") or "")
        if msg_type in {"interactiveCard", "actionCard"} or any(
            k in payload for k in ("cardData", "actionCard", "card")
        ):
            raw_card = (
                payload.get("cardData")
                if "cardData" in payload
                else payload.get("actionCard", payload.get("card", payload.get("content")))
            )
            parsed = self._parse_interactive_card(
                event_id=event_id,
                session_id=session_id,
                raw_card=raw_card,
                task_id=task_id,
            )
            return CallbackParseOutcome(event=parsed)

        extracted_text = ""
        text_obj = payload.get("text")
        if isinstance(text_obj, Mapping):
            extracted_text = str(text_obj.get("content", ""))
        elif isinstance(text_obj, str):
            extracted_text = text_obj
        elif "content" in payload:
            extracted_text = str(payload.get("content", ""))

        return CallbackParseOutcome(
            event=ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.TEXT,
                text=extracted_text,
                task_id=task_id,
                metadata={"platform": self.platform_name, "msgtype": msg_type or "text"},
            )
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()


__all__ = ["DingTalkTransport"]
