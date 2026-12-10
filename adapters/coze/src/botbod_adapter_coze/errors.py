"""扣子（Coze）适配器错误映射与双层凭据脱敏工具。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    map_http_status_to_error_code,
    parse_retry_after_ms,
    redact_text,
)

# 匹配三段式 JWT 令牌，防止未带固定前缀的 OAuth/JWT 凭据在日志或错误消息中泄露
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")


def sanitize_coze_text(text: str, *, secrets: Sequence[str] = ()) -> str:
    """执行双重脱敏：先替换实例持有的明文令牌与 JWT，再调用底座脱敏器。"""
    if not text:
        return text
    cleaned = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in cleaned:
            cleaned = cleaned.replace(secret, "***")
    cleaned = _JWT_RE.sub("***", cleaned)
    return redact_text(cleaned)


def make_coze_error(
    code: AdapterErrorCode | str,
    message: str,
    *,
    secrets: Sequence[str] = (),
    retryable: bool | None = None,
    retry_after_ms: int | None = None,
    upstream_status: int | None = None,
    http_status: int | None = None,
    cause: BaseException | None = None,
) -> AdapterError:
    """构造经过双重脱敏的 AdapterError 异常实例。"""
    safe_message = sanitize_coze_text(message, secrets=secrets)
    return AdapterError(
        code,
        safe_message,
        retryable=retryable,
        retry_after_ms=retry_after_ms,
        upstream_status=upstream_status,
        http_status=http_status,
        cause=cause,
    )


def map_coze_business_code(
    code: int | str | None,
    msg: str = "",
    *,
    http_status: int | None = None,
    retry_after_ms: int | None = None,
    secrets: Sequence[str] = (),
) -> AdapterError:
    """将 Coze OpenAPI 业务错误码映射为标准 AdapterError。"""
    safe_msg = sanitize_coze_text(msg or "Coze 上游业务异常", secrets=secrets)
    raw_code_str = str(code).strip().lower() if code is not None else ""

    if raw_code_str in {"4100", "4101", "unauthorized", "auth_invalid", "invalid_token"}:
        return make_coze_error(
            AdapterErrorCode.AUTH_INVALID,
            f"Coze 鉴权失败 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=False,
            upstream_status=http_status or 401,
            http_status=http_status,
        )
    if raw_code_str in {"4102", "token_expired", "auth_expired"}:
        return make_coze_error(
            AdapterErrorCode.AUTH_EXPIRED,
            f"Coze 访问令牌已过期 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=False,
            upstream_status=http_status or 401,
            http_status=http_status,
        )
    if raw_code_str in {"4200", "permission_denied", "forbidden"}:
        return make_coze_error(
            AdapterErrorCode.PERMISSION_DENIED,
            f"Coze 权限不足 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=False,
            upstream_status=http_status or 403,
            http_status=http_status,
        )
    if raw_code_str in {"4015", "4290", "rate_limited", "too_many_requests"}:
        return make_coze_error(
            AdapterErrorCode.RATE_LIMITED,
            f"Coze 请求触发限流 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=True,
            retry_after_ms=retry_after_ms,
            upstream_status=http_status or 429,
            http_status=http_status,
        )
    if raw_code_str in {"4000", "4006", "invalid_param", "invalid_request"}:
        return make_coze_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"Coze 请求参数非法 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=False,
            upstream_status=http_status,
            http_status=http_status,
        )
    if raw_code_str in {"4040", "not_found", "task_not_found", "chat_not_found"}:
        return make_coze_error(
            AdapterErrorCode.TASK_NOT_FOUND,
            f"Coze 目标任务或会话不存在 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=False,
            upstream_status=http_status or 404,
            http_status=http_status,
        )
    if raw_code_str in {"timeout", "upstream_timeout", "5004"}:
        return make_coze_error(
            AdapterErrorCode.UPSTREAM_TIMEOUT,
            f"Coze 上游处理超时 ({raw_code_str}): {safe_msg}",
            secrets=secrets,
            retryable=True,
            upstream_status=http_status or 504,
            http_status=http_status,
        )

    if http_status is not None and 100 <= http_status <= 599:
        mapped_code, retryable = map_http_status_to_error_code(http_status)
        return make_coze_error(
            mapped_code,
            f"Coze 服务返回错误 (http={http_status}, code={raw_code_str or 'unknown'}): {safe_msg}",
            secrets=secrets,
            retryable=retryable,
            retry_after_ms=retry_after_ms,
            upstream_status=http_status,
            http_status=http_status,
        )

    return make_coze_error(
        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
        f"Coze 上游异常 ({raw_code_str or 'unknown'}): {safe_msg}",
        secrets=secrets,
        retryable=True,
    )


def map_coze_http_error(
    status_code: int,
    body_text: str = "",
    retry_after_header: str | None = None,
    *,
    secrets: Sequence[str] = (),
) -> AdapterError:
    """结合 HTTP 状态码、Retry-After 头与 Coze JSON 错误体映射标准 AdapterError。"""
    retry_after_ms = parse_retry_after_ms(retry_after_header)
    safe_body = sanitize_coze_text(body_text, secrets=secrets).strip()

    parsed_code: Any = None
    parsed_msg: str = safe_body
    if safe_body:
        try:
            payload = json.loads(safe_body)
            if isinstance(payload, dict):
                parsed_code = payload.get("code")
                raw_msg = payload.get("msg") or payload.get("message") or ""
                if isinstance(raw_msg, str) and raw_msg.strip():
                    parsed_msg = sanitize_coze_text(raw_msg, secrets=secrets)
        except json.JSONDecodeError:
            pass

    if status_code == 401:
        return make_coze_error(
            AdapterErrorCode.AUTH_INVALID,
            f"Coze HTTP 401 鉴权失败: {parsed_msg or 'unauthorized'}",
            secrets=secrets,
            retryable=False,
            upstream_status=401,
            http_status=401,
        )
    if status_code == 429:
        return make_coze_error(
            AdapterErrorCode.RATE_LIMITED,
            f"Coze HTTP 429 触发限流: {parsed_msg or 'rate limited'}",
            secrets=secrets,
            retryable=True,
            retry_after_ms=retry_after_ms,
            upstream_status=429,
            http_status=429,
        )
    if parsed_code is not None and str(parsed_code).strip() not in {"", "0"}:
        return map_coze_business_code(
            parsed_code,
            parsed_msg,
            http_status=status_code,
            retry_after_ms=retry_after_ms,
            secrets=secrets,
        )

    mapped_code, retryable = map_http_status_to_error_code(status_code)
    detail = (
        f"Coze HTTP {status_code} 错误: {parsed_msg}"
        if parsed_msg
        else f"Coze HTTP {status_code} 错误"
    )
    return make_coze_error(
        mapped_code,
        detail,
        secrets=secrets,
        retryable=retryable,
        retry_after_ms=retry_after_ms,
        upstream_status=status_code,
        http_status=status_code,
    )


__all__ = [
    "make_coze_error",
    "map_coze_business_code",
    "map_coze_http_error",
    "sanitize_coze_text",
]
