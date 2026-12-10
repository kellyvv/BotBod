"""Standard Webhooks 签发、多密钥轮转验签、时间窗防御与并发安全防重放守卫。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict

from .errors import AdapterError, AdapterErrorCode

DEFAULT_TOLERANCE_SECONDS = 300
HEADER_WEBHOOK_ID = "webhook-id"
HEADER_WEBHOOK_TIMESTAMP = "webhook-timestamp"
HEADER_WEBHOOK_SIGNATURE = "webhook-signature"

_INT_TIMESTAMP_RE = re.compile(r"^\d{1,20}$", re.ASCII)
_SECRET_PREFIX = "whsec_"


class WebhookBadRequestError(AdapterError):
    """Standard Webhooks 缺失请求头或参数格式非法错误（建议 HTTP 400）。"""

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(
            AdapterErrorCode.PROTOCOL_ERROR,
            message,
            retryable=False,
            http_status=400,
            cause=cause,
        )


class WebhookUnauthorizedError(AdapterError):
    """Standard Webhooks 超时窗、密钥无效或签名校验失败错误（建议 HTTP 401）。"""

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(
            AdapterErrorCode.AUTH_INVALID,
            message,
            retryable=False,
            http_status=401,
            cause=cause,
        )


class WebhookReplayError(AdapterError):
    """Standard Webhooks 合法窗口内重复 webhook-id 拦截错误（建议 HTTP 409）。"""

    def __init__(self, message: str) -> None:
        super().__init__(
            AdapterErrorCode.PROTOCOL_ERROR,
            message,
            retryable=False,
            http_status=409,
        )


class VerifiedWebhook(BaseModel):
    """Standard Webhooks 验签通过后的标准化上下文。"""

    model_config = ConfigDict(extra="forbid")

    msg_id: str
    timestamp: int
    payload: bytes
    matched_version: str = "v1"


class ReplayGuard:
    """线程与协程安全的 TTL 防重放缓存（支持容量上限与惰性淘汰）。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = float(DEFAULT_TOLERANCE_SECONDS),
        max_entries: int = 10_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        if max_entries <= 0:
            raise ValueError("max_entries 必须大于 0")
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = max_entries
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, float] = OrderedDict()

    def _evict_expired(self, now_val: float) -> None:
        expired_keys: list[str] = []
        for k, expires_at in self._entries.items():
            if expires_at <= now_val:
                expired_keys.append(k)
            else:
                # 由于条目按写入时间及固定 TTL 递增，遇到未过期条目可停止扫描
                break
        for k in expired_keys:
            self._entries.pop(k, None)

    def check_and_record_sync(self, key: str) -> bool:
        """若 key 未在有效窗口内出现过则记录并返回 True，重复则返回 False。"""
        if not key:
            raise ValueError("防重放键 key 不能为空")
        with self._lock:
            now_val = self._clock()
            self._evict_expired(now_val)
            existing_exp = self._entries.get(key)
            if existing_exp is not None and existing_exp > now_val:
                return False
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            self._entries[key] = now_val + self._ttl_seconds
            return True

    async def check_and_record(self, key: str) -> bool:
        """异步包装入口，与同步调用共享同一锁保护状态。"""
        return self.check_and_record_sync(key)

    def size(self) -> int:
        with self._lock:
            self._evict_expired(self._clock())
            return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def decode_webhook_secret(secret: str | bytes, *, allow_raw: bool = False) -> bytes:
    """解码 Standard Webhooks 签名密钥，严格拒绝空密钥或非规范降级。"""
    if isinstance(secret, bytes):
        if not secret:
            raise WebhookUnauthorizedError("webhook 密钥字节不能为空")
        return secret

    if not isinstance(secret, str):
        raise WebhookUnauthorizedError("webhook 密钥类型非法")

    stripped = secret.strip()
    if not stripped:
        raise WebhookUnauthorizedError("webhook 密钥不能为空字符串")

    if stripped.startswith(_SECRET_PREFIX):
        b64_part = stripped[len(_SECRET_PREFIX) :]
        if not b64_part:
            raise WebhookUnauthorizedError("whsec_ 密钥主体不能为空")
        try:
            decoded = base64.b64decode(b64_part, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WebhookUnauthorizedError("whsec_ 密钥 Base64 解码失败", cause=exc) from exc
        if not decoded:
            raise WebhookUnauthorizedError("whsec_ 解码后密钥字节为空")
        return decoded

    if allow_raw:
        return stripped.encode("utf-8")

    raise WebhookUnauthorizedError("webhook 密钥必须使用 whsec_ 前缀 Base64 格式")


def _to_payload_bytes(payload: bytes | str) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raise WebhookBadRequestError("webhook 请求体必须为 bytes 或 str")


def compute_webhook_signature(
    secret: str | bytes,
    msg_id: str,
    timestamp: int,
    payload: bytes | str,
    *,
    allow_raw_secret: bool = False,
) -> str:
    """按照 Standard Webhooks 规范计算 v1,<base64> 签名字符串。"""
    if not msg_id or not msg_id.strip():
        raise WebhookBadRequestError("webhook-id 不能为空")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        raise WebhookBadRequestError("webhook-timestamp 必须为整数")
    if timestamp < 0:
        raise WebhookBadRequestError("webhook-timestamp 不能为负数")

    key_bytes = decode_webhook_secret(secret, allow_raw=allow_raw_secret)
    payload_bytes = _to_payload_bytes(payload)
    signed_content = f"{msg_id}.{timestamp}.".encode() + payload_bytes
    digest = hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
    sig_b64 = base64.b64encode(digest).decode("ascii")
    return f"v1,{sig_b64}"


def sign_webhook(
    secret: str | bytes,
    payload: bytes | str,
    *,
    msg_id: str | None = None,
    timestamp: int | None = None,
    allow_raw_secret: bool = False,
) -> dict[str, str]:
    """签发 Standard Webhooks 三项标准请求头。"""
    resolved_id = msg_id if msg_id is not None else f"msg_{uuid.uuid4().hex}"
    if not resolved_id.strip():
        raise WebhookBadRequestError("webhook-id 不能为空")
    resolved_ts = timestamp if timestamp is not None else int(time.time())
    signature = compute_webhook_signature(
        secret,
        resolved_id,
        resolved_ts,
        payload,
        allow_raw_secret=allow_raw_secret,
    )
    return {
        HEADER_WEBHOOK_ID: resolved_id,
        HEADER_WEBHOOK_TIMESTAMP: str(resolved_ts),
        HEADER_WEBHOOK_SIGNATURE: signature,
    }


def _extract_case_insensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for k, v in headers.items():
        if isinstance(k, str) and isinstance(v, str):
            normalized[k.lower()] = v
    return normalized


def verify_webhook(
    headers: Mapping[str, str],
    payload: bytes | str,
    secrets: str | bytes | Sequence[str | bytes],
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
    replay_guard: ReplayGuard | None = None,
    allow_raw_secret: bool = False,
) -> VerifiedWebhook:
    """校验 Standard Webhooks 请求头、时间窗、多密钥轮转签名及重放拦截。"""
    norm_headers = _extract_case_insensitive_headers(headers)
    msg_id = norm_headers.get(HEADER_WEBHOOK_ID, "").strip()
    ts_raw = norm_headers.get(HEADER_WEBHOOK_TIMESTAMP, "").strip()
    sig_header = norm_headers.get(HEADER_WEBHOOK_SIGNATURE, "").strip()

    if not msg_id:
        raise WebhookBadRequestError("缺失必填请求头 webhook-id")
    if not ts_raw:
        raise WebhookBadRequestError("缺失必填请求头 webhook-timestamp")
    if not sig_header:
        raise WebhookBadRequestError("缺失必填请求头 webhook-signature")

    if not _INT_TIMESTAMP_RE.match(ts_raw):
        raise WebhookBadRequestError("webhook-timestamp 必须为 1 到 20 位非负十进制整数秒时间戳")
    try:
        ts_value = int(ts_raw)
    except ValueError as exc:
        raise WebhookBadRequestError("webhook-timestamp 解析失败", cause=exc) from exc

    if tolerance_seconds < 0:
        raise WebhookUnauthorizedError("非法的防重放时间容差配置")
    current_ts = now if now is not None else int(time.time())
    if abs(current_ts - ts_value) > tolerance_seconds:
        raise WebhookUnauthorizedError(
            f"webhook 时间戳超出允许容差窗 ({tolerance_seconds}s)"
        )

    candidate_sigs: list[str] = []
    for token in sig_header.split():
        if token.startswith("v1,") and len(token) > 3:
            candidate_sigs.append(token)
    if not candidate_sigs:
        raise WebhookUnauthorizedError("webhook-signature 中未包含合法的 v1 签名")

    secret_list: Sequence[str | bytes]
    if isinstance(secrets, (str, bytes)):
        secret_list = [secrets]
    else:
        secret_list = list(secrets)
    if not secret_list:
        raise WebhookUnauthorizedError("未配置任何可用的 webhook 验签密钥")

    payload_bytes = _to_payload_bytes(payload)
    decoded_keys = [decode_webhook_secret(sec, allow_raw=allow_raw_secret) for sec in secret_list]
    signed_content = f"{msg_id}.{ts_value}.".encode() + payload_bytes

    matched = False
    for key_bytes in decoded_keys:
        digest = hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
        expected_sig_bytes = f"v1,{base64.b64encode(digest).decode('ascii')}".encode()
        for candidate in candidate_sigs:
            if hmac.compare_digest(candidate.encode("utf-8"), expected_sig_bytes):
                matched = True

    if not matched:
        raise WebhookUnauthorizedError("webhook 签名校验未通过")

    if replay_guard is not None and not replay_guard.check_and_record_sync(msg_id):
        raise WebhookReplayError(f"检测到重复投递的 webhook-id: {msg_id}")

    return VerifiedWebhook(
        msg_id=msg_id,
        timestamp=ts_value,
        payload=payload_bytes,
        matched_version="v1",
    )


__all__ = [
    "DEFAULT_TOLERANCE_SECONDS",
    "HEADER_WEBHOOK_ID",
    "HEADER_WEBHOOK_SIGNATURE",
    "HEADER_WEBHOOK_TIMESTAMP",
    "ReplayGuard",
    "VerifiedWebhook",
    "WebhookBadRequestError",
    "WebhookReplayError",
    "WebhookUnauthorizedError",
    "compute_webhook_signature",
    "decode_webhook_secret",
    "sign_webhook",
    "verify_webhook",
]
