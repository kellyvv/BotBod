"""飞书开放平台合法过渡传输实现（支持令牌单飞刷新、单次重试、验签与卡片降级）。"""

from __future__ import annotations

import asyncio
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
    DEFAULT_FEISHU_ALLOWED_HOSTS,
    FeishuConfig,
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

_FEISHU_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_FEISHU_MESSAGE_PATH = "/open-apis/im/v1/messages"
_FEISHU_APPROVAL_NOTIFY_PATH = "/open-apis/im/v1/approvals/notify"

# 飞书开放平台明确指示租户访问令牌失效/过期的业务状态码
_FEISHU_TOKEN_EXPIRED_CODES: frozenset[int] = frozenset(
    {
        99991661,  # 缺少有效令牌
        99991663,  # tenant_access_token 失效或过期
        99991664,  # app_access_token 失效或过期
        99991668,  # user_access_token 失效
        99991677,  # token 已过期
    }
)
_FEISHU_CREDENTIAL_INVALID_CODES: frozenset[int] = frozenset(
    {
        10003,  # 无效参数或应用标识错误
        10014,  # app_secret 错误
        20001,  # 应用凭据校验失败
    }
)


def _get_header_ci(headers: Mapping[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for key, val in headers.items():
        if key.lower() == target_lower:
            return val
    return None


def _is_expired_hint(code: Any, msg: str) -> bool:
    if isinstance(code, int) and code in _FEISHU_TOKEN_EXPIRED_CODES:
        return True
    low = msg.lower()
    return "expired" in low or "invalid token" in low or "access_token" in low or "过期" in msg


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


class FeishuTransport(XiaodouTransport):
    """飞书开放平台合法过渡桥接传输器。"""

    def __init__(
        self,
        config: FeishuConfig,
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
            default_hosts=DEFAULT_FEISHU_ALLOWED_HOSTS,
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
        return TransportMode.FEISHU.value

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
                detail="飞书开放平台过渡通道凭据未配置（需提供 app_id/app_secret 或有效令牌）",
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
            detail="飞书开放平台过渡通道就绪",
        )

    def _is_token_fresh(self) -> bool:
        if not self._cached_token:
            return False
        if self._token_expires_at == float("inf"):
            return True
        # 自适应刷新提前量，避免短有效期令牌（如 expire <= 30s）击穿单飞锁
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
                "飞书通道凭据未配置，无法获取 tenant_access_token",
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

            # 若另一协程在锁外已刷新出新代次有效令牌，则直接复用避免重复调用平台接口
            if (
                force_refresh
                and failed_generation is not None
                and self._token_generation != failed_generation
                and self._is_token_fresh()
            ):
                assert self._cached_token is not None
                return self._cached_token

            if not (self._config.app_id and self._config.app_secret):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_EXPIRED,
                    "飞书静态访问令牌已失效且未配置 app_id 与 app_secret 自动刷新",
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
                    _FEISHU_TOKEN_PATH,
                    json={
                        "app_id": self._config.app_id,
                        "app_secret": self._config.app_secret,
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
                    f"飞书获取 tenant_access_token 失败: {exc.message}",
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
                    "飞书令牌接口响应体格式异常，非 JSON 对象",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            biz_code = data.get("code", 0)
            biz_msg = str(data.get("msg", ""))
            if biz_code != 0:
                err_code = (
                    AdapterErrorCode.AUTH_EXPIRED
                    if _is_expired_hint(biz_code, biz_msg)
                    and biz_code not in _FEISHU_CREDENTIAL_INVALID_CODES
                    else AdapterErrorCode.AUTH_INVALID
                )
                raise build_sanitized_error(
                    err_code,
                    f"飞书令牌刷新被拒绝 (code={biz_code}): {biz_msg}",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    upstream_status=response.status_code,
                    http_status=401,
                )

            token_val = data.get("tenant_access_token")
            if not isinstance(token_val, str) or not token_val.strip():
                raise build_sanitized_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "飞书令牌接口响应缺少有效的 tenant_access_token",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            expire_raw = data.get("expire", 7200)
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
                "飞书通道凭据未配置，拒绝发送外部消息",
                extra_secrets=self._secrets(),
                retryable=False,
            )

        target_receive_id = self._config.chat_id or session_id
        payload = {
            "receive_id": target_receive_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        }
        params = {"receive_id_type": self._config.receive_id_type}

        retried = False
        for attempt in range(2):
            token, gen = await self._get_token_with_generation()
            headers = {"Authorization": f"Bearer {token}"}
            sanitized_send_err: AdapterError | None = None
            should_retry_auth = False
            try:
                response: HttpResponseData = await self._http.post(
                    _FEISHU_MESSAGE_PATH,
                    params=params,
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
                        f"飞书消息发送失败: {exc.message}",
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
                    "飞书消息接口返回非对象 JSON",
                    extra_secrets=self._secrets(),
                    upstream_status=response.status_code,
                )

            biz_code = resp_data.get("code", 0)
            biz_msg = str(resp_data.get("msg", ""))
            if biz_code == 0:
                msg_id: str | None = None
                inner_data = resp_data.get("data")
                if isinstance(inner_data, Mapping) and inner_data.get("message_id"):
                    msg_id = str(inner_data["message_id"])
                return TransportSendResult(
                    accepted=True,
                    external_message_id=msg_id,
                    platform=self.platform_name,
                    retried_after_refresh=retried,
                )

            if _is_expired_hint(biz_code, biz_msg):
                if attempt == 0:
                    retried = True
                    await self.ensure_access_token(
                        force_refresh=True,
                        failed_generation=gen,
                    )
                    continue
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_EXPIRED,
                    f"飞书业务接口令牌过期且重试后仍失效 (code={biz_code}): {biz_msg}",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    upstream_status=response.status_code,
                    http_status=401,
                )

            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"飞书消息接口返回业务错误 (code={biz_code}): {biz_msg}",
                extra_secrets=self._secrets(),
                retryable=False,
                upstream_status=response.status_code,
            )

        raise build_sanitized_error(  # pragma: no cover
            AdapterErrorCode.AUTH_EXPIRED,
            "飞书消息发送鉴权失败",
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
        # 严格禁止调用业务消息发送端点 _FEISHU_MESSAGE_PATH；仅登记并尝试独立审批状态端点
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
                    _FEISHU_APPROVAL_NOTIFY_PATH,
                    headers={"Authorization": f"Bearer {token}"},
                    json=notice_payload,
                )
                delivered = True
            except AdapterError as exc:
                # 若测试桩或开放平台未挂载独立审批回执路径（例如返回 404/405/501），降级为本地记录
                if exc.upstream_status not in (404, 405, 501):
                    safe_err = redact_xiaodou_text(exc.message, extra_secrets=self._secrets())
                    _LOGGER.warning(
                        "飞书独立审批状态通知失败 (approval_id=%s, status=%s): %s",
                        approval_id,
                        exc.upstream_status,
                        safe_err,
                    )
            except Exception as exc:
                safe_err = redact_xiaodou_text(str(exc), extra_secrets=self._secrets())
                _LOGGER.warning(
                    "飞书独立审批状态通知发生未知异常 (approval_id=%s): %s",
                    approval_id,
                    safe_err,
                )

        return TransportApprovalResult(
            delivered=delivered,
            platform=self.platform_name,
            aborted_outbound=aborted_outbound,
            notice_id=f"feishu-approval-{approval_id}",
        )

    async def cancel_task(self, *, task_id: str) -> bool:
        self.cancelled_tasks.append(task_id)
        return True

    def _verify_inbound_auth(
        self,
        headers: Mapping[str, str],
        raw_bytes: bytes,
        payload: Mapping[str, Any],
        now: int | None,
    ) -> None:
        encrypt_key = (
            self._config.encrypt_key
            if isinstance(self._config.encrypt_key, str) and self._config.encrypt_key.strip()
            else None
        )
        verification_token = (
            self._config.verification_token
            if isinstance(self._config.verification_token, str)
            and self._config.verification_token.strip()
            else None
        )

        # 零入站鉴权凭据默认安全闭锁，禁止无任何认证的伪造回调放行
        if encrypt_key is None and verification_token is None:
            raise build_sanitized_error(
                AdapterErrorCode.AUTH_INVALID,
                "飞书未配置任何入站鉴权凭据，安全闭锁拒绝未授权回调",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=401,
                upstream_status=401,
            )

        is_url_challenge = payload.get("type") == "url_verification"
        signature = _get_header_ci(headers, "X-Lark-Signature")
        ts_raw = _get_header_ci(headers, "X-Lark-Request-Timestamp")
        nonce_raw = _get_header_ci(headers, "X-Lark-Request-Nonce")

        # 普通事件回调只要配置了 encrypt_key，强制校验签名三要素请求头与时间窗，绝不可剥离头绕过
        must_verify_signature = bool(
            encrypt_key is not None
            and (not is_url_challenge or verification_token is None)
        )
        if must_verify_signature:
            assert encrypt_key is not None
            if not signature or not ts_raw or nonce_raw is None or not nonce_raw.strip():
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "飞书回调缺少签名、时间戳或随机串请求头",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )
            verify_timestamp_window(
                ts_raw,
                tolerance_seconds=self._timestamp_tolerance_seconds,
                now=now,
            )
            signing_prefix = f"{ts_raw}{nonce_raw}{encrypt_key}".encode()
            expected_sig = hashlib.sha256(signing_prefix + raw_bytes).hexdigest()
            if not hmac.compare_digest(
                signature.strip().lower().encode("utf-8"),
                expected_sig.encode("utf-8"),
            ):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "飞书回调 X-Lark-Signature 验签失败",
                    extra_secrets=self._secrets(),
                    retryable=False,
                    http_status=401,
                    upstream_status=401,
                )

        if verification_token is not None:
            header_obj = payload.get("header")
            body_token = payload.get("token")
            if body_token is None and isinstance(header_obj, Mapping):
                body_token = header_obj.get("token")
            if body_token is None:
                body_token = _get_header_ci(headers, "X-Feishu-Verification-Token")

            # 挑战请求或未配 encrypt_key 时强制校验 token；已签名普通事件若含 token 也须匹配
            if is_url_challenge or encrypt_key is None:
                if not isinstance(body_token, str) or not hmac.compare_digest(
                    body_token.encode("utf-8"),
                    verification_token.encode("utf-8"),
                ):
                    raise build_sanitized_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "飞书回调 verification_token 校验失败",
                        extra_secrets=self._secrets(),
                        retryable=False,
                        http_status=401,
                        upstream_status=401,
                    )
            elif body_token is not None and (
                not isinstance(body_token, str)
                or not hmac.compare_digest(
                    body_token.encode("utf-8"),
                    verification_token.encode("utf-8"),
                )
            ):
                raise build_sanitized_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "飞书回调携带的 verification_token 与配置不匹配",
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
                    text=f"飞书交互卡片格式损坏，无法解析 JSON（{exc.msg}）",
                    raw_error_reason=f"json_decode_error: {exc.msg}",
                    task_id=task_id,
                )

        if not isinstance(card_obj, Mapping):
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="飞书交互卡片结构无效：期望 JSON 对象",
                raw_error_reason="card_payload_not_mapping",
                task_id=task_id,
            )

        title_valid, title = self._extract_card_title(card_obj)
        if not title_valid:
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="飞书交互卡片标题结构无效：包含非预期嵌套字段，已降级为文本提示",
                raw_error_reason="card_invalid_title_structure",
                task_id=task_id,
            )

        body_valid, body_parts = self._extract_card_body_parts(card_obj)
        if not body_valid:
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="飞书交互卡片正文结构无效：包含非预期嵌套字段，已降级为文本提示",
                raw_error_reason="card_invalid_body_structure",
                task_id=task_id,
            )

        if not title and not body_parts:
            return ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.CARD_DEGRADED,
                text="飞书交互卡片结构残缺：缺少标题与正文元素",
                raw_error_reason="card_missing_title_and_elements",
                task_id=task_id,
            )

        raw_card_id = card_obj.get("card_id")
        id_ok, coerced_card_id = _coerce_scalar_text(raw_card_id)
        card_id = (coerced_card_id if id_ok and coerced_card_id else event_id)[:64]
        final_title = (title or "飞书交互卡片")[:128]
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

    @staticmethod
    def _extract_card_title(card_obj: Mapping[str, Any]) -> tuple[bool, str]:
        header = card_obj.get("header")
        if header is not None:
            if not isinstance(header, Mapping):
                return False, ""
            title_obj = header.get("title")
            if title_obj is not None:
                if isinstance(title_obj, Mapping):
                    if "content" not in title_obj or title_obj.get("content") is None:
                        return False, ""
                    content_val = title_obj.get("content")
                    ok, text = _coerce_scalar_text(content_val)
                    if not ok:
                        return False, ""
                    if text:
                        return True, text
                else:
                    ok, text = _coerce_scalar_text(title_obj)
                    if not ok:
                        return False, ""
                    if text:
                        return True, text

        raw_title = card_obj.get("title")
        if raw_title is not None:
            ok, text = _coerce_scalar_text(raw_title)
            if not ok:
                return False, ""
            if text:
                return True, text
        return True, ""

    @staticmethod
    def _extract_card_body_parts(card_obj: Mapping[str, Any]) -> tuple[bool, list[str]]:
        parts: list[str] = []
        raw_body = card_obj.get("body")
        if raw_body is not None:
            ok, text = _coerce_scalar_text(raw_body)
            if not ok:
                return False, []
            if text:
                parts.append(text)
        elif card_obj.get("text") is not None:
            ok, text = _coerce_scalar_text(card_obj.get("text"))
            if not ok:
                return False, []
            if text:
                parts.append(text)

        elements = card_obj.get("elements")
        if elements is not None:
            if not isinstance(elements, list):
                return False, []
            for elem in elements:
                if not isinstance(elem, Mapping):
                    return False, []
                content = elem.get("content")
                if content is not None:
                    ok, text = _coerce_scalar_text(content)
                    if not ok:
                        return False, []
                    if text:
                        parts.append(text)
                text_obj = elem.get("text")
                if text_obj is not None:
                    if isinstance(text_obj, Mapping):
                        if "content" not in text_obj or text_obj.get("content") is None:
                            return False, []
                        ok, text = _coerce_scalar_text(text_obj.get("content"))
                        if not ok:
                            return False, []
                        if text:
                            parts.append(text)
                    else:
                        ok, text = _coerce_scalar_text(text_obj)
                        if not ok:
                            return False, []
                        if text:
                            parts.append(text)
        return True, parts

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
                f"飞书回调载荷 JSON 解析失败: {exc}",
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
                "飞书回调载荷必须为 JSON 对象",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=400,
            )

        # 优先校验签名与令牌，拒绝未授权请求返回 401
        self._verify_inbound_auth(headers, raw_bytes, payload, now)

        # 处理 URL 验证握手请求
        challenge_resp = handle_challenge_request(
            payload,
            expected_token=self._config.verification_token,
        )
        if challenge_resp is not None:
            return CallbackParseOutcome(
                is_challenge=True,
                challenge_response=challenge_resp,
            )

        header_obj = payload.get("header")
        header_map = header_obj if isinstance(header_obj, Mapping) else {}
        event_obj = payload.get("event")
        event_map = event_obj if isinstance(event_obj, Mapping) else payload

        raw_event_id = (
            header_map.get("event_id")
            or payload.get("uuid")
            or payload.get("event_id")
            or event_map.get("event_id")
        )
        if not isinstance(raw_event_id, str) or not raw_event_id.strip():
            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "飞书回调事件缺少唯一 event_id 标识",
                extra_secrets=self._secrets(),
                retryable=False,
                http_status=400,
            )
        event_id = raw_event_id.strip()

        message_obj = event_map.get("message")
        message_map = message_obj if isinstance(message_obj, Mapping) else {}

        session_id = str(
            message_map.get("chat_id")
            or event_map.get("chat_id")
            or event_map.get("open_chat_id")
            or self._config.chat_id
            or "feishu-default"
        )[:128]
        task_id_raw = event_map.get("task_id") or payload.get("task_id")
        task_id = str(task_id_raw)[:128] if task_id_raw else None

        msg_type = str(
            message_map.get("message_type")
            or message_map.get("msg_type")
            or event_map.get("msg_type")
            or ("interactive" if "card" in event_map or "action" in event_map else "text")
        )

        if msg_type == "interactive" or "card" in event_map:
            raw_card = message_map.get("content")
            if raw_card is None:
                raw_card = event_map.get("card")
            if raw_card is None and "action" in event_map:
                action = event_map["action"]
                raw_card = {
                    "title": "交互按钮触发",
                    "body": json.dumps(action, ensure_ascii=False)
                    if isinstance(action, Mapping)
                    else str(action),
                }
            parsed = self._parse_interactive_card(
                event_id=event_id,
                session_id=session_id,
                raw_card=raw_card,
                task_id=task_id,
            )
            return CallbackParseOutcome(event=parsed)

        raw_content = message_map.get("content", event_map.get("text", ""))
        extracted_text = ""
        if isinstance(raw_content, str):
            stripped = raw_content.strip()
            if stripped.startswith("{"):
                try:
                    content_json = json.loads(stripped)
                    if isinstance(content_json, Mapping) and "text" in content_json:
                        extracted_text = str(content_json["text"])
                    else:
                        extracted_text = raw_content
                except json.JSONDecodeError:
                    extracted_text = raw_content
            else:
                extracted_text = raw_content
        elif isinstance(raw_content, Mapping):
            extracted_text = str(raw_content.get("text", ""))
        else:
            extracted_text = str(raw_content)

        return CallbackParseOutcome(
            event=ParsedCallbackEvent(
                event_id=event_id,
                session_id=session_id,
                kind=InboundEventKind.TEXT,
                text=extracted_text,
                task_id=task_id,
                metadata={"platform": self.platform_name, "msg_type": msg_type},
            )
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()


__all__ = ["FeishuTransport"]
