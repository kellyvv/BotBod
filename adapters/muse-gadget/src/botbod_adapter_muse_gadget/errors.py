"""Meta MUSE 北向适配器异常类型、双层凭据脱敏与 13 项标准错误码映射。"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    map_http_status_to_error_code,
    redact_text,
)

# 仅匹配公开刷新令牌格式与三段式 JWT；严禁出现任何专有短前缀字面量
_HATCH_REFRESH_RE = re.compile(r"hatch_refresh:[A-Za-z0-9._~+/=\-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")


class MuseProtocolError(Exception):
    """底层线格式解码、Noise 握手或控制流分帧违规异常。"""


class MusePairingError(Exception):
    """Link v5 配对加密、计数器校验或会话超时异常。"""


def sanitize_muse_text(
    text: str,
    *,
    secrets: Iterable[str | None] = (),
) -> str:
    """执行双层脱敏：先做实例级精确字面替换（含去前缀裸串），再过通用正则与底座脱敏。"""
    if not text:
        return ""
    sanitized = str(text)

    # 先按长度降序替换具体密钥字面量，防止短子串先破坏长串匹配
    literals: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        cleaned = str(secret).strip()
        if len(cleaned) >= 4:
            literals.add(cleaned)
        if ":" in cleaned:
            bare = cleaned.rsplit(":", 1)[-1].strip()
            if len(bare) >= 4:
                literals.add(bare)
    for literal in sorted(literals, key=len, reverse=True):
        if literal in sanitized:
            sanitized = sanitized.replace(literal, "***")

    sanitized = _HATCH_REFRESH_RE.sub("***", sanitized)
    sanitized = _JWT_RE.sub("***", sanitized)
    sanitized = redact_text(sanitized)
    return sanitized


def make_muse_error(
    code: AdapterErrorCode,
    message: str,
    *,
    secrets: Iterable[str | None] = (),
    retryable: bool | None = None,
    retry_after_ms: int | None = None,
    upstream_status: int | None = None,
    cause: BaseException | None = None,
) -> AdapterError:
    """构造已完成双层脱敏的标准 AdapterError。"""
    safe_msg = sanitize_muse_text(message, secrets=secrets)
    return AdapterError(
        code,
        safe_msg,
        retryable=retryable,
        retry_after_ms=retry_after_ms,
        upstream_status=upstream_status,
        cause=cause,
    )


def map_muse_http_error(
    status_code: int,
    detail: str = "",
    *,
    secrets: Iterable[str | None] = (),
    retry_after_ms: int | None = None,
    auth_expired_retryable: bool = False,
) -> AdapterError:
    """按 MUSE 协议语义将 HTTP 状态码精确映射为 13 项标准错误码。"""
    if status_code == 401:
        code = (
            AdapterErrorCode.AUTH_EXPIRED
            if auth_expired_retryable
            else AdapterErrorCode.AUTH_INVALID
        )
        retryable = auth_expired_retryable
    elif status_code == 403:
        code = AdapterErrorCode.PERMISSION_DENIED
        retryable = False
    elif status_code == 429:
        code = AdapterErrorCode.RATE_LIMITED
        retryable = True
    elif status_code in (502, 503, 504):
        code = AdapterErrorCode.UPSTREAM_UNAVAILABLE
        retryable = True
        if retry_after_ms is None:
            retry_after_ms = 5000
    else:
        code, retryable = map_http_status_to_error_code(status_code)

    base_detail = detail.strip() or f"MUSE 上游请求失败 (HTTP {status_code})"
    return make_muse_error(
        code,
        base_detail,
        secrets=secrets,
        retryable=retryable,
        retry_after_ms=retry_after_ms,
        upstream_status=status_code,
    )


__all__ = [
    "MusePairingError",
    "MuseProtocolError",
    "make_muse_error",
    "map_muse_http_error",
    "sanitize_muse_text",
]
