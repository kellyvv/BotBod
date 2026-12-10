"""IM 开放平台公共桥接原语：URL 挑战校验、事件幂等去重、HMAC 辅助与 UTF-8 截断。"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from .errors import AdapterError, AdapterErrorCode
from .webhooks import DEFAULT_TOLERANCE_SECONDS, ReplayGuard

_INT_RE = re.compile(r"^\d{1,20}$", re.ASCII)


class EventDeduplicator:
    """基于 TTL 窗口的 IM 回调事件幂等去重器。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = float(DEFAULT_TOLERANCE_SECONDS),
        max_entries: int = 20_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._guard = ReplayGuard(
            ttl_seconds=ttl_seconds,
            max_entries=max_entries,
            clock=clock,
        )

    def accept_once_sync(self, event_id: str, *, namespace: str = "default") -> bool:
        """同步检查 event_id 是否为首次接收；重复事件返回 False。"""
        if not event_id or not event_id.strip():
            raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "IM 事件去重键 event_id 不能为空")
        scoped_key = f"{namespace}:{event_id}"
        return self._guard.check_and_record_sync(scoped_key)

    async def accept_once(self, event_id: str, *, namespace: str = "default") -> bool:
        """异步检查 event_id 是否为首次接收；重复事件返回 False。"""
        return self.accept_once_sync(event_id, namespace=namespace)

    def size(self) -> int:
        return self._guard.size()

    def clear(self) -> None:
        self._guard.clear()


def handle_challenge_request(
    payload: Mapping[str, Any],
    *,
    expected_token: str | None = None,
    type_field: str = "type",
    challenge_types: frozenset[str] = frozenset({"url_verification"}),
    token_field: str = "token",
    challenge_field: str = "challenge",
) -> dict[str, Any] | None:
    """处理 Slack/飞书等 IM 平台 URL 验证挑战请求；非挑战事件返回 None。"""
    if not isinstance(payload, Mapping):
        raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "挑战回调载荷必须为字典对象")

    msg_type = payload.get(type_field)
    if msg_type not in challenge_types:
        return None

    if expected_token is not None:
        actual_token = payload.get(token_field)
        if not isinstance(actual_token, str) or not hmac.compare_digest(
            actual_token.encode("utf-8"), expected_token.encode("utf-8")
        ):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "IM 挑战校验令牌不匹配",
                retryable=False,
                http_status=401,
                upstream_status=401,
            )

    challenge_val = payload.get(challenge_field)
    if challenge_val is None or (isinstance(challenge_val, str) and not challenge_val):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"挑战回调缺失非空 {challenge_field} 字段",
            retryable=False,
            http_status=400,
        )

    return {"challenge": challenge_val}


def verify_timestamp_window(
    timestamp_raw: int | str,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
) -> int:
    """校验时间戳是否在允许的容差窗口内，返回解析后的整数秒时间戳。"""
    if isinstance(timestamp_raw, bool):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "时间戳不能为布尔值",
            http_status=400,
        )
    if isinstance(timestamp_raw, int):
        if timestamp_raw < 0:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "时间戳不能为负数",
                http_status=400,
            )
        ts_val = timestamp_raw
    elif isinstance(timestamp_raw, str):
        stripped = timestamp_raw.strip()
        if not _INT_RE.match(stripped):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "时间戳必须为 1 到 20 位非负十进制整数",
                http_status=400,
            )
        try:
            ts_val = int(stripped)
        except ValueError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "时间戳整数解析失败",
                http_status=400,
                cause=exc,
            ) from exc
    else:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "时间戳类型非法",
            http_status=400,
        )

    if tolerance_seconds < 0:
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "防重放容差窗口配置非法",
            http_status=401,
        )

    current_ts = now if now is not None else int(time.time())
    if abs(current_ts - ts_val) > tolerance_seconds:
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            f"请求时间戳超出 {tolerance_seconds}s 容差窗",
            http_status=401,
        )
    return ts_val


def verify_hmac_sha256_hex(
    secret: str | bytes,
    signing_payload: bytes | str,
    signature: str,
    *,
    prefix: str = "",
) -> bool:
    """常量时间比对十六进制 HMAC-SHA256 签名（支持可选前缀如 v0=）。"""
    if not secret or not isinstance(signature, str) or not signature:
        return False
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    payload_bytes = (
        signing_payload.encode("utf-8") if isinstance(signing_payload, str) else signing_payload
    )

    candidate = signature
    if prefix:
        if not candidate.startswith(prefix):
            return False
        candidate = candidate[len(prefix) :]

    expected_hex = hmac.new(secret_bytes, payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(
        candidate.lower().encode("utf-8"),
        expected_hex.encode("utf-8"),
    )


def truncate_text_utf8_bytes(
    text: str,
    max_bytes: int,
    *,
    suffix: str = "...[已截断]",
) -> str:
    """按 UTF-8 字节预算安全截断文本，绝不截断多字节字符造成乱码。"""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text

    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        return suffix_bytes[:max_bytes].decode("utf-8", errors="ignore")

    budget = max_bytes - len(suffix_bytes)
    prefix_text = raw[:budget].decode("utf-8", errors="ignore")
    return f"{prefix_text}{suffix}"


__all__ = [
    "EventDeduplicator",
    "handle_challenge_request",
    "truncate_text_utf8_bytes",
    "verify_hmac_sha256_hex",
    "verify_timestamp_window",
]
