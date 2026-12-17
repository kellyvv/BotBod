"""BotBod 远端物理 MCP 2.0（2026-07-28 / SEP-3415）事件订阅与 Standard Webhooks 投递模块。

提供面向 OpenAI Dots 及一切支持 MCP Events（io.modelcontextprotocol/events）的通用事件能力：
1. 原生扩展方法：events/list、events/subscribe、events/unsubscribe；
2. Standard Webhooks 签名投递：webhook-id / webhook-timestamp / webhook-signature /
   X-MCP-Subscription-Id（基于 delivery.secret `whsec_...` 的 HMAC-SHA256）；
3. 严守物理安全红线：零远程静默开麦、跨 Bot 与私有设备严格隔离、严禁泄露 nonce_token
   与 whsec_ 密钥、默认 HTTPS + SSRF/DNS 重绑定/重定向防绕过保护。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend
from jsonschema import Draft202012Validator
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    PaginatedRequestParams,
    RequestParams,
)
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from botbod_hub.mcp_server.auth import extract_bot_id
from botbod_hub.mcp_server.schemas import find_forbidden_mic_key
from botbod_hub.security.redaction import RedactingLogFilter, mask_secrets

if TYPE_CHECKING:
    from botbod_hub.core.hub_core import HubCore
    from botbod_hub.core.models import HubEvent
    from botbod_hub.northbridge.mcp_inbox import VoiceInboxMessage

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

# =====================================================================
# 协议常量与默认安全参数
# =====================================================================

MCP_EVENTS_EXTENSION_ID = "io.modelcontextprotocol/events"
MCP_EVENTS_PROTOCOL_VERSION = "2026-07-28"
MCP_EVENTS_REQUIRED_SCOPE = "physical:read"
MCP_EVENT_METHODS: frozenset[str] = frozenset(
    {
        "events/list",
        "events/subscribe",
        "events/unsubscribe",
    }
)

VERIFICATION_EVENT_TYPE = "io.modelcontextprotocol.events.verification"
DEFAULT_SUBSCRIPTION_TTL_MS = 3_600_000
MIN_SUBSCRIPTION_TTL_MS = 60_000
MAX_SUBSCRIPTION_TTL_MS = 86_400_000
DEFAULT_REFRESH_RATIO = 0.85
MAX_EVENT_PAYLOAD_BYTES = 256 * 1024  # 256 KiB（对齐 SEP-3415 上限）
MAX_SUBSCRIPTIONS_PER_PRINCIPAL = 64
MAX_TOTAL_SUBSCRIPTIONS = 512
DEFAULT_HISTORY_BUFFER_SIZE = 512
DEFAULT_WEBHOOK_TIMEOUT_S = 10.0
DEFAULT_WEBHOOK_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY_S = 0.5
DEFAULT_MAX_CONCURRENT_DELIVERIES = 32
DEFAULT_MAX_PENDING_DELIVERIES = 2048
DEFAULT_SIGNATURE_TOLERANCE_S = 300
MIN_WEBHOOK_SECRET_BYTES = 8
MAX_WEBHOOK_SECRET_LENGTH = 512

_WHSEC_PREFIX = "whsec_"
_BASE64_STD_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_CURSOR_EPOCH_RE = re.compile(r"^cur_([0-9a-f]{8})_(\d{1,18})$")
_CURSOR_LEGACY_RE = re.compile(r"^cur_(\d{1,18})$")
_LIST_CURSOR_RE = re.compile(r"^evpage_(\d{1,6})$")
_IPV4_NUM_PART_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]+|\d+)$")
_FORBIDDEN_PRIVATE_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
)
_RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({408, 425, 429, 500, 502, 503, 504})


def _utc_iso(ts_ms: int | None = None) -> str:
    """将毫秒时间戳格式化为标准 ISO-8601 UTC 字符串（末尾 Z）。"""
    secs = (ts_ms / 1000.0) if ts_ms is not None else time.time()
    return datetime.fromtimestamp(secs, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_cursor(seq: int, *, epoch: str | None = None) -> str:
    seq_val = max(0, int(seq))
    if epoch:
        return f"cur_{epoch}_{seq_val:012d}"
    return f"cur_{seq_val:012d}"


def _parse_cursor(raw: str) -> tuple[str | None, int]:
    """解析事件游标，同时兼容带纪元标识（cur_<epoch>_<seq>）与无纪元（cur_<seq>）格式。"""
    cleaned = raw.strip()
    m_epoch = _CURSOR_EPOCH_RE.fullmatch(cleaned)
    if m_epoch:
        return m_epoch.group(1), int(m_epoch.group(2))
    m_legacy = _CURSOR_LEGACY_RE.fullmatch(cleaned)
    if m_legacy:
        return None, int(m_legacy.group(1))
    raise ValueError(f"非法事件游标格式: {raw!r}")


# =====================================================================
# Standard Webhooks（whsec_ + HMAC-SHA256）纯函数实现
# =====================================================================


def parse_webhook_secret(secret: str) -> bytes:
    """解析并校验 Standard Webhooks `whsec_<base64>` 签名密钥，返回原始密钥字节。"""
    if not isinstance(secret, str):
        raise ValueError("delivery.secret 必须为字符串")
    cleaned = secret.strip()
    if not cleaned or len(cleaned) > MAX_WEBHOOK_SECRET_LENGTH:
        raise ValueError("delivery.secret 不能为空且长度不得超过 512 字符")
    if not cleaned.startswith(_WHSEC_PREFIX):
        raise ValueError("delivery.secret 必须遵循 Standard Webhooks 格式并以 whsec_ 开头")
    b64_part = cleaned[len(_WHSEC_PREFIX) :]
    if not b64_part or (len(b64_part) % 4) == 1 or not _BASE64_STD_RE.fullmatch(b64_part):
        raise ValueError("delivery.secret 后段不是合法的 Base64 编码")
    padded = b64_part + ("=" * ((4 - len(b64_part) % 4) % 4))
    try:
        key_bytes = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("delivery.secret Base64 解码失败") from exc
    if len(key_bytes) < MIN_WEBHOOK_SECRET_BYTES:
        raise ValueError(
            f"delivery.secret 解码后长度不足 {MIN_WEBHOOK_SECRET_BYTES} 字节，无法满足签名强度"
        )
    return key_bytes


def sign_standard_webhook(
    *,
    secret: str,
    webhook_id: str,
    webhook_timestamp: int | str,
    raw_body: bytes,
) -> str:
    """按 Standard Webhooks 规范计算 HMAC-SHA256 签名（返回 `v1,<base64>`）。"""
    if not isinstance(webhook_id, str) or not webhook_id.strip():
        raise ValueError("webhook_id 不能为空")
    clean_id = webhook_id.strip()
    if "." in clean_id or any(ch.isspace() or ord(ch) < 32 for ch in clean_id):
        raise ValueError("webhook_id 不能包含点号、空白或控制字符")
    ts_str = str(webhook_timestamp).strip()
    if not ts_str or not re.fullmatch(r"\d{1,16}", ts_str):
        raise ValueError("webhook_timestamp 必须为非负整数 Unix 秒级时间戳")
    if not isinstance(raw_body, (bytes, bytearray)):
        raise TypeError("raw_body 必须为原始字节串")
    key_bytes = parse_webhook_secret(secret)
    signed_content = f"{clean_id}.{ts_str}.".encode() + bytes(raw_body)
    digest = hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(digest).decode('ascii')}"


def build_standard_webhook_headers(
    *,
    subscription_id: str,
    secret: str,
    raw_body: bytes,
    webhook_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """构造含 Standard Webhooks 三件套与 X-MCP-Subscription-Id 的完整出站请求头。"""
    msg_id = (webhook_id or f"msg_{uuid.uuid4().hex[:24]}").strip()
    ts_int = int(time.time()) if timestamp is None else int(timestamp)
    signature = sign_standard_webhook(
        secret=secret,
        webhook_id=msg_id,
        webhook_timestamp=ts_int,
        raw_body=raw_body,
    )
    return {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts_int),
        "webhook-signature": signature,
        "X-MCP-Subscription-Id": subscription_id,
    }


def verify_standard_webhook_signature(
    *,
    secret: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    tolerance_seconds: int = DEFAULT_SIGNATURE_TOLERANCE_S,
    now: int | None = None,
) -> bool:
    """按 Standard Webhooks 规范执行时间窗校验与恒定时间 HMAC-SHA256 验签。"""
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    webhook_id = lowered.get("webhook-id", "")
    ts_raw = lowered.get("webhook-timestamp", "")
    sig_header = lowered.get("webhook-signature", "")
    if not webhook_id or not ts_raw or not sig_header:
        return False
    if not re.fullmatch(r"\d{1,16}", ts_raw):
        return False
    ts_int = int(ts_raw)
    current = int(time.time()) if now is None else int(now)
    if tolerance_seconds >= 0 and abs(current - ts_int) > tolerance_seconds:
        return False
    try:
        expected = sign_standard_webhook(
            secret=secret,
            webhook_id=webhook_id,
            webhook_timestamp=ts_int,
            raw_body=raw_body,
        )
    except (ValueError, TypeError):
        return False
    expected_token = expected.split(",", 1)[1]
    for candidate in sig_header.split():
        if "," not in candidate:
            continue
        ver, provided = candidate.split(",", 1)
        if ver == "v1" and provided and hmac.compare_digest(provided, expected_token):
            return True
    return False


# =====================================================================
# Webhook URL 安全校验与 SSRF 防护
# =====================================================================


def _is_non_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断 IP 是否属于环回、私网、链路本地、保留或未指定等非公网地址。"""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_non_public_ip(ip_obj.ipv4_mapped)
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _is_private_ip_literal(host: str) -> bool:
    """判断主机名是否为非公网 IP 字面量。"""
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _is_non_public_ip(ip_obj)


def _is_exact_private_host_allowed(clean_host: str, allowed_hosts: frozenset[str]) -> bool:
    """仅当白名单以精确条目显式列出内网/环回主机时豁免私网校验，通配符与公网域名一律不豁免。"""
    if not clean_host or not allowed_hosts or clean_host not in allowed_hosts:
        return False
    return bool(
        clean_host == "localhost"
        or clean_host.endswith(_FORBIDDEN_PRIVATE_HOST_SUFFIXES)
        or _is_private_ip_literal(clean_host)
    )


def _is_host_allowed(host: str, allowed_hosts: frozenset[str]) -> bool:
    """检查目标主机是否命中显式白名单（支持精确域名与受控 `*.example.com` 二级以上后缀）。"""
    clean_host = host.strip().lower().rstrip(".")
    if not clean_host or not allowed_hosts:
        return False
    if clean_host in allowed_hosts:
        return True
    if clean_host == "localhost" or clean_host.endswith(_FORBIDDEN_PRIVATE_HOST_SUFFIXES):
        return False
    for entry in allowed_hosts:
        if entry.startswith("*.") and len(entry) > 2:
            suffix = entry[2:]
            if "*" not in suffix and "." in suffix and clean_host.endswith(f".{suffix}"):
                return True
    return False


def _is_nonstandard_numeric_ipv4_host(host: str) -> bool:
    """识别并阻断十进制整数、十六进制、八进制及简写形式的混淆 IPv4 字面量（防 SSRF 绕过）。"""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return False
    if not all(_IPV4_NUM_PART_RE.fullmatch(part) for part in parts):
        return False
    # 若本身已是标准四段十进制 IPv4，则交由 ipaddress.ip_address 精确校验网段
    try:
        ipaddress.IPv4Address(host)
        return False
    except ValueError:
        return True


def validate_webhook_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    allow_private_urls: bool = False,
    allowed_hosts: frozenset[str] = frozenset(),
) -> str:
    """校验 Webhook 回调地址格式、传输协议及基础 SSRF 边界。"""
    if not isinstance(url, str):
        raise ValueError("delivery.url 必须为字符串")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048:
        raise ValueError("delivery.url 不能为空且长度不得超过 2048 字符")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("delivery.url 不能包含空白或控制字符")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = {"https", "http"} if allow_insecure_http else {"https"}
    if scheme not in allowed_schemes:
        if allow_insecure_http:
            raise ValueError("delivery.url 必须使用 https:// 或 http:// 协议")
        raise ValueError("出于安全要求，delivery.url 必须使用 https:// 协议")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("delivery.url 禁止内嵌账号或密码凭据")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("delivery.url 缺少合法主机名")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("delivery.url 端口号非法") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("delivery.url 端口号超出 1..65535 合法范围")

    if _is_nonstandard_numeric_ipv4_host(host):
        raise ValueError("出于防 SSRF 保护，禁止使用整数、十六进制、八进制或简写 IPv4 地址")

    if allowed_hosts and not _is_host_allowed(host, allowed_hosts):
        raise ValueError("出于安全要求，delivery.url 主机未在允许的 Webhook 域名白名单中")

    skip_private_check = allow_private_urls or _is_exact_private_host_allowed(host, allowed_hosts)
    if not skip_private_check:
        if host == "localhost" or host.endswith(_FORBIDDEN_PRIVATE_HOST_SUFFIXES):
            raise ValueError("出于防 SSRF 保护，禁止将本机或内网域名注册为 Webhook 回调地址")
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            ip_obj = None
        if ip_obj is not None and _is_non_public_ip(ip_obj):
            raise ValueError("出于防 SSRF 保护，禁止将环回、私有或保留网段 IP 注册为 Webhook 地址")

    return cleaned


async def _resolve_and_validate_public_ips(
    host: str,
    port: int,
    *,
    allow_private_urls: bool,
    allowed_hosts: frozenset[str],
) -> list[str]:
    """一次性解析并校验目标主机所有 IP 均为公网全局地址，返回可直接建连的固定 IP 列表。"""
    clean_host = host.strip().lower().rstrip(".")
    if not clean_host:
        raise ValueError("Webhook 主机名不能为空")
    if _is_nonstandard_numeric_ipv4_host(clean_host):
        raise ValueError("目标主机属于非标准混淆 IPv4 字面量，已触发 SSRF 拦截")
    if allowed_hosts and not _is_host_allowed(clean_host, allowed_hosts):
        raise ValueError("Webhook 主机未在允许的域名白名单中，已触发出站拦截")
    skip_private_check = allow_private_urls or _is_exact_private_host_allowed(
        clean_host, allowed_hosts
    )
    if not skip_private_check:
        if clean_host == "localhost" or clean_host.endswith(_FORBIDDEN_PRIVATE_HOST_SUFFIXES):
            raise ValueError("Webhook 主机命中本机或内网域名后缀，已触发 SSRF 拦截")
    try:
        ip_literal = ipaddress.ip_address(clean_host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if not skip_private_check and _is_non_public_ip(ip_literal):
            raise ValueError("目标 IP 属于非公网保留网段，已触发 SSRF 拦截")
        return [str(ip_literal)]

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Webhook 主机域名解析失败: {exc}") from exc
    if not infos:
        raise ValueError("Webhook 主机域名未解析到有效地址")

    pinned_ips: list[str] = []
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        if not sockaddr:
            raise ValueError("Webhook 域名解析返回空地址结构，已触发 fail-closed 拦截")
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError("Webhook 域名解析返回非法 IP 地址，已触发 fail-closed 拦截") from exc
        if not skip_private_check and _is_non_public_ip(resolved_ip):
            raise ValueError("Webhook 域名解析命中私网或环回地址，已触发 DNS 重绑定拦截")
        ip_text = str(resolved_ip)
        if ip_text not in pinned_ips:
            pinned_ips.append(ip_text)
    if not pinned_ips:
        raise ValueError("Webhook 主机域名未解析到可用地址")
    return pinned_ips


async def _check_dns_resolves_public(
    url: str,
    *,
    allow_private_urls: bool,
    allowed_hosts: frozenset[str],
) -> list[str]:
    """校验 URL 对应主机的 DNS 解析结果全部位于公网，返回已校验公网 IP 列表。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return []
    if allowed_hosts and not _is_host_allowed(host, allowed_hosts):
        raise ValueError("Webhook 主机未在允许的域名白名单中，已触发出站拦截")
    if allow_private_urls or _is_exact_private_host_allowed(host, allowed_hosts):
        return []
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return await _resolve_and_validate_public_ips(
        host,
        port,
        allow_private_urls=allow_private_urls,
        allowed_hosts=allowed_hosts,
    )


class _SsrfBlockedError(httpcore.ConnectError):
    """底层建连阶段触发 SSRF 或 DNS 重绑定硬拦截的专属不可重试异常。"""


def _is_ssrf_blocked_exception(exc: BaseException) -> bool:
    """沿异常链检查是否由 _SsrfBlockedError 触发，避免对被拦截目标做无意义重试。"""
    cur: BaseException | None = exc
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        if isinstance(cur, _SsrfBlockedError):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


class _SsrfSafeNetworkBackend(AnyIOBackend):
    """在 TCP 建连瞬间执行单次解析校验并直连已固定公网 IP，彻底消除 DNS 重绑定 TOCTOU。"""

    def __init__(
        self,
        *,
        allow_private_urls: bool = False,
        allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__()
        self._allow_private_urls = allow_private_urls
        self._allowed_hosts = allowed_hosts

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        clean_host = host.strip().lower().rstrip(".")
        if self._allowed_hosts and not _is_host_allowed(clean_host, self._allowed_hosts):
            raise _SsrfBlockedError("Webhook 主机未在允许的域名白名单中，已触发出站拦截")
        if self._allow_private_urls or _is_exact_private_host_allowed(
            clean_host, self._allowed_hosts
        ):
            return await super().connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        try:
            pinned_ips = await _resolve_and_validate_public_ips(
                clean_host,
                port,
                allow_private_urls=False,
                allowed_hosts=self._allowed_hosts,
            )
        except ValueError as exc:
            raise _SsrfBlockedError(str(exc)) from exc

        last_exc: Exception | None = None
        for ip_str in pinned_ips:
            try:
                # 直接连接校验后的公网 IP；外层 httpcore 自动以原域名完成 TLS SNI 与 Host 校验
                return await super().connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError(f"无法连接至已解析公网主机: {clean_host}")


class _SsrfSafeHttpTransport(httpx.AsyncHTTPTransport):
    """绑定防 DNS 重绑定网络后端的出站异步 HTTP 传输层。"""

    def __init__(
        self,
        *,
        allow_private_urls: bool = False,
        allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(trust_env=False)
        ssl_ctx = self._pool._ssl_context
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_ctx,
            max_connections=64,
            max_keepalive_connections=16,
            keepalive_expiry=15.0,
            network_backend=_SsrfSafeNetworkBackend(
                allow_private_urls=allow_private_urls,
                allowed_hosts=allowed_hosts,
            ),
        )


# =====================================================================
# 物理硬件标准事件目录定义（events/list）
# =====================================================================


@dataclass(frozen=True)
class McpEventDefinition:
    """单个 MCP 2.0 物理硬件标准事件类型定义及其预编译校验器。"""

    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    payload_schema: dict[str, Any]
    delivery_modes: tuple[str, ...] = ("webhook",)
    input_validator: Draft202012Validator = field(init=False, repr=False)

    def __post_init__(self) -> None:
        Draft202012Validator.check_schema(self.input_schema)
        Draft202012Validator.check_schema(self.payload_schema)
        object.__setattr__(self, "input_validator", Draft202012Validator(self.input_schema))

    def to_wire_dict(self) -> dict[str, Any]:
        """导出同时兼容 SEP-3415 与 OpenAI MCP Events（2026-07-28）`events/list` 的事件目录项。"""
        modes = list(self.delivery_modes)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "delivery": modes,
            "deliveryModes": modes,
            "inputSchema": self.input_schema,
            "payloadSchema": self.payload_schema,
        }


def _build_default_event_catalog() -> tuple[McpEventDefinition, ...]:
    """构建 BotBod `/mcp` 通用的 5 类物理硬件标准事件目录。"""
    return (
        McpEventDefinition(
            name="hardware.voice_message",
            title="硬件主动语音消息",
            description=(
                "当用户主动按下实体硬件侧键说话并完成语音转写后触发"
                "（纯用户物理触发，绝不远程静默开麦）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "可选：仅订阅指定物理设备节点编号",
                    }
                },
                "additionalProperties": False,
            },
            payload_schema={
                "type": "object",
                "properties": {
                    "message_id": {"type": "string"},
                    "node_id": {"type": "string"},
                    "bot_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "turn_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "text": {"type": "string"},
                    "created_at_ms": {"type": "integer"},
                    "_truncated": {"type": "boolean"},
                },
                "required": ["message_id", "node_id", "bot_id", "text", "created_at_ms"],
                "additionalProperties": False,
            },
        ),
        McpEventDefinition(
            name="hardware.device_status",
            title="物理设备状态变更",
            description="当物理硬件上线、离线或终端状态机发生流转时触发。",
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "可选：仅订阅指定物理设备节点编号",
                    },
                    "states": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "idle",
                                "listening",
                                "thinking",
                                "responding",
                                "speaking",
                                "waiting_approval",
                                "error",
                                "offline",
                            ],
                        },
                        "minItems": 1,
                        "maxItems": 8,
                        "uniqueItems": True,
                        "description": "可选：仅订阅指定终端状态集合",
                    },
                },
                "additionalProperties": False,
            },
            payload_schema={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "bot_id": {"type": ["string", "null"]},
                    "state": {"type": "string"},
                    "detail": {"type": "string"},
                    "session_id": {"type": ["string", "null"]},
                    "turn_id": {"type": ["string", "null"]},
                    "ts_ms": {"type": "integer"},
                    "_truncated": {"type": "boolean"},
                },
                "required": ["node_id", "state", "ts_ms"],
                "additionalProperties": False,
            },
        ),
        McpEventDefinition(
            name="hardware.approval_prompt",
            title="物理审批弹窗发起",
            description=(
                "当某项高风险动作在物理硬件屏幕弹出确认审批时触发（已强制剥离一次性物理防伪令牌）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "可选：仅订阅指定物理设备节点编号",
                    },
                    "risk_levels": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["low", "medium", "high", "critical"],
                        },
                        "minItems": 1,
                        "maxItems": 4,
                        "uniqueItems": True,
                        "description": "可选：仅订阅指定风险等级列表",
                    },
                },
                "additionalProperties": False,
            },
            payload_schema={
                "type": "object",
                "properties": {
                    "approval_id": {"type": "string"},
                    "interaction_id": {"type": ["string", "null"]},
                    "node_id": {"type": "string"},
                    "bot_id": {"type": ["string", "null"]},
                    "action": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "risk_level": {"type": "string"},
                    "ttl_seconds": {"type": ["number", "integer", "null"]},
                    "expires_at_ms": {"type": ["integer", "null"]},
                    "options": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                    },
                    "approval_strategy": {"type": ["string", "null"]},
                    "_truncated": {"type": "boolean"},
                },
                "required": ["approval_id", "node_id", "action", "title", "risk_level"],
                "additionalProperties": False,
            },
        ),
        McpEventDefinition(
            name="hardware.approval_resolved",
            title="物理审批裁决完成",
            description="当用户在实体硬件按下确认/拒绝键，或审批超时/离线闭锁结束时触发。",
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "可选：仅订阅指定物理设备节点编号",
                    },
                    "decisions": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["approve", "deny", "timeout", "cancelled"],
                        },
                        "minItems": 1,
                        "maxItems": 4,
                        "uniqueItems": True,
                        "description": "可选：仅订阅指定裁决结果列表",
                    },
                },
                "additionalProperties": False,
            },
            payload_schema={
                "type": "object",
                "properties": {
                    "approval_id": {"type": "string"},
                    "interaction_id": {"type": ["string", "null"]},
                    "node_id": {"type": "string"},
                    "bot_id": {"type": ["string", "null"]},
                    "decision": {"type": "string"},
                    "source": {"type": "string"},
                    "selected_option_index": {"type": ["integer", "null"]},
                    "selected_option_label": {"type": ["string", "null"]},
                    "decided_at_ms": {"type": "integer"},
                    "_truncated": {"type": "boolean"},
                },
                "required": ["approval_id", "node_id", "decision", "source", "decided_at_ms"],
                "additionalProperties": False,
            },
        ),
        McpEventDefinition(
            name="hardware.bot_switched",
            title="硬件激活 Bot 切换",
            description="当用户通过硬件按键或语音口语点名切换当前对话 Bot 时触发。",
            input_schema={
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "可选：仅订阅指定物理设备节点编号",
                    }
                },
                "additionalProperties": False,
            },
            payload_schema={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "active_bot_id": {"type": "string"},
                    "previous_bot_id": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                    "ts_ms": {"type": "integer"},
                    "_truncated": {"type": "boolean"},
                },
                "required": ["node_id", "active_bot_id", "ts_ms"],
                "additionalProperties": False,
            },
        ),
    )


DEFAULT_MCP_EVENT_CATALOG: tuple[McpEventDefinition, ...] = _build_default_event_catalog()
DEFAULT_MCP_EVENT_MAP: dict[str, McpEventDefinition] = {
    item.name: item for item in DEFAULT_MCP_EVENT_CATALOG
}


# =====================================================================
# JSON-RPC 2.0 / MCP 2.0 请求参数模型
# =====================================================================


class EventsListParams(PaginatedRequestParams):
    """`events/list` 请求参数模型（支持标准分页 cursor 与 2026-07-28 `_meta`）。"""

    model_config = ConfigDict(populate_by_name=True)


class WebhookDeliveryInput(BaseModel):
    """`events/subscribe` Webhook 投递目标配置（强制 Standard Webhooks 密钥）。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["webhook"] = Field(
        default="webhook",
        validation_alias=AliasChoices("mode", "type"),
    )
    url: str = Field(
        min_length=1,
        max_length=2048,
        validation_alias=AliasChoices("url", "callbackUrl", "callback_url"),
    )
    secret: str = Field(min_length=1, max_length=MAX_WEBHOOK_SECRET_LENGTH)
    verify: bool | None = None


class EventsSubscribeParams(RequestParams):
    """`events/subscribe` 请求参数模型（支持新建、续期、游标断点续传与 OpenAI maxAgeMs 字段）。"""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    delivery: WebhookDeliveryInput
    subscription_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("subscriptionId", "subscription_id", "id"),
        max_length=128,
    )
    cursor: str | None = Field(default=None, max_length=128)
    ttl_ms: int | None = Field(default=None, alias="ttlMs")
    max_age_ms: int | None = Field(default=None, alias="maxAgeMs")

    @field_validator("ttl_ms", "max_age_ms", mode="before")
    @classmethod
    def _reject_bool_ttl(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("ttlMs / maxAgeMs 不接受布尔值")
        return value


class EventsUnsubscribeParams(RequestParams):
    """`events/unsubscribe` 请求参数模型（兼容按订阅号或按事件条件退订）。"""

    model_config = ConfigDict(populate_by_name=True)

    subscription_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("subscriptionId", "subscription_id", "id"),
        max_length=128,
    )
    name: str | None = Field(default=None, max_length=128)
    arguments: dict[str, Any] | None = None
    delivery: dict[str, Any] | None = None


# =====================================================================
# 订阅台账、历史记录与 Standard Webhooks 投递引擎
# =====================================================================


@dataclass
class McpEventSubscription:
    """单条活跃的 MCP 2.0 Webhook 事件订阅记录（密钥受 0600 受控落盘保护，绝不外泄）。"""

    subscription_id: str
    event_name: str
    arguments: dict[str, Any]
    url: str
    secret: str
    principal_key: str
    bot_id: str | None
    created_at_ms: int
    expires_at_ms: int
    refresh_before_ms: int
    delivered_count: int = 0
    failed_count: int = 0
    last_delivery_status: int | None = None
    last_error: str | None = None

    def is_expired(self, now_ms: int | None = None) -> bool:
        cur = int(time.time() * 1000) if now_ms is None else now_ms
        return cur >= self.expires_at_ms

    def to_safe_summary(self) -> dict[str, Any]:
        """导出供观测或诊断使用的完全脱敏摘要（绝不含 secret）。"""
        return {
            "subscriptionId": self.subscription_id,
            "name": self.event_name,
            "url": self.url,
            "botId": self.bot_id,
            "arguments": dict(self.arguments),
            "createdAt": _utc_iso(self.created_at_ms),
            "expiresAt": _utc_iso(self.expires_at_ms),
            "refreshBefore": _utc_iso(self.refresh_before_ms),
            "deliveredCount": self.delivered_count,
            "failedCount": self.failed_count,
            "lastDeliveryStatus": self.last_delivery_status,
            "lastError": self.last_error,
        }


@dataclass(frozen=True)
class _RecordedMcpEvent:
    """带有单调游标序号与实例纪元的标准事件记录（用于断线重放缓冲）。"""

    seq: int
    epoch: str
    event_id: str
    name: str
    timestamp: str
    node_id: str | None
    bot_id: str | None
    data: dict[str, Any]

    @property
    def cursor(self) -> str:
        return _format_cursor(self.seq, epoch=self.epoch)


@dataclass(frozen=True)
class McpEventsConfig:
    """MCP 2.0 事件引擎运行策略配置。"""

    allow_insecure_http: bool = False
    allow_private_webhook_urls: bool = False
    allowed_webhook_hosts: frozenset[str] = frozenset()
    verify_webhook_challenge: bool = False
    verification_event_type: str = VERIFICATION_EVENT_TYPE
    strict_wire_format: bool = False
    webhook_timeout_s: float = DEFAULT_WEBHOOK_TIMEOUT_S
    webhook_max_retries: int = DEFAULT_WEBHOOK_MAX_RETRIES
    retry_base_delay_s: float = DEFAULT_RETRY_BASE_DELAY_S
    max_subscriptions_per_principal: int = MAX_SUBSCRIPTIONS_PER_PRINCIPAL
    max_total_subscriptions: int = MAX_TOTAL_SUBSCRIPTIONS
    default_ttl_ms: int = DEFAULT_SUBSCRIPTION_TTL_MS
    max_ttl_ms: int = MAX_SUBSCRIPTION_TTL_MS
    history_buffer_size: int = DEFAULT_HISTORY_BUFFER_SIZE
    max_concurrent_deliveries: int = DEFAULT_MAX_CONCURRENT_DELIVERIES
    max_pending_deliveries: int = DEFAULT_MAX_PENDING_DELIVERIES
    page_size: int = 50

    @classmethod
    def from_hub_config(cls, config: Any) -> McpEventsConfig:
        """从 HubConfig.extra_sections['mcp']['events'] 与环境变量解析可选配置覆盖。"""
        env_raw_hosts = os.environ.get("BOTBOD_MCP_EVENTS_ALLOWED_HOSTS", "")
        env_hosts: set[str] = {
            item.strip().lower().rstrip(".") for item in env_raw_hosts.split(",") if item.strip()
        }

        def _env_bool(env_name: str, default: bool) -> bool:
            raw = os.environ.get(env_name)
            if raw is None or not raw.strip():
                return default
            return raw.strip().lower() in {"1", "true", "yes", "on"}

        env_verify = _env_bool("BOTBOD_MCP_EVENTS_VERIFY_CHALLENGE", False)
        env_verify_type = (
            os.environ.get("BOTBOD_MCP_EVENTS_VERIFICATION_TYPE", "").strip()
            or VERIFICATION_EVENT_TYPE
        )
        env_strict_wire = _env_bool("BOTBOD_MCP_EVENTS_STRICT_WIRE_FORMAT", False)

        extra = getattr(config, "extra_sections", None)
        mcp_sec = extra.get("mcp") if isinstance(extra, Mapping) else None
        ev_sec = mcp_sec.get("events") if isinstance(mcp_sec, Mapping) else None
        if not isinstance(ev_sec, Mapping):
            return cls(
                allowed_webhook_hosts=frozenset(env_hosts),
                verify_webhook_challenge=env_verify,
                verification_event_type=env_verify_type,
                strict_wire_format=env_strict_wire,
            )

        raw_hosts = ev_sec.get("allowed_webhook_hosts")
        cfg_hosts: set[str] = (
            {
                str(h).strip().lower().rstrip(".")
                for h in raw_hosts
                if isinstance(h, str) and h.strip()
            }
            if isinstance(raw_hosts, Sequence) and not isinstance(raw_hosts, (str, bytes))
            else set()
        )
        hosts = frozenset(cfg_hosts | env_hosts)
        cfg_verify = bool(ev_sec.get("verify_webhook_challenge", False))
        cfg_verify_type = (
            str(ev_sec.get("verification_event_type") or "").strip() or VERIFICATION_EVENT_TYPE
        )
        cfg_strict_wire = bool(ev_sec.get("strict_wire_format", False))

        def _pos_float(key: str, default: float) -> float:
            raw = ev_sec.get(key)
            if raw is None or isinstance(raw, bool):
                return default
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return default
            return val if math.isfinite(val) and val > 0 else default

        def _pos_int(key: str, default: int, *, minimum: int = 0) -> int:
            raw = ev_sec.get(key)
            if raw is None or isinstance(raw, bool):
                return default
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return default
            return max(minimum, val)

        return cls(
            allow_insecure_http=bool(ev_sec.get("allow_insecure_http", False)),
            allow_private_webhook_urls=bool(ev_sec.get("allow_private_webhook_urls", False)),
            allowed_webhook_hosts=hosts,
            verify_webhook_challenge=_env_bool("BOTBOD_MCP_EVENTS_VERIFY_CHALLENGE", cfg_verify),
            verification_event_type=(
                os.environ.get("BOTBOD_MCP_EVENTS_VERIFICATION_TYPE", "").strip() or cfg_verify_type
            ),
            strict_wire_format=_env_bool("BOTBOD_MCP_EVENTS_STRICT_WIRE_FORMAT", cfg_strict_wire),
            webhook_timeout_s=_pos_float("webhook_timeout_s", DEFAULT_WEBHOOK_TIMEOUT_S),
            webhook_max_retries=_pos_int(
                "webhook_max_retries", DEFAULT_WEBHOOK_MAX_RETRIES, minimum=0
            ),
            retry_base_delay_s=_pos_float("retry_base_delay_s", DEFAULT_RETRY_BASE_DELAY_S),
            max_subscriptions_per_principal=_pos_int(
                "max_subscriptions_per_principal", MAX_SUBSCRIPTIONS_PER_PRINCIPAL, minimum=1
            ),
            max_total_subscriptions=_pos_int(
                "max_total_subscriptions", MAX_TOTAL_SUBSCRIPTIONS, minimum=1
            ),
            default_ttl_ms=_pos_int(
                "default_ttl_ms", DEFAULT_SUBSCRIPTION_TTL_MS, minimum=MIN_SUBSCRIPTION_TTL_MS
            ),
            max_ttl_ms=_pos_int(
                "max_ttl_ms", MAX_SUBSCRIPTION_TTL_MS, minimum=MIN_SUBSCRIPTION_TTL_MS
            ),
            history_buffer_size=_pos_int(
                "history_buffer_size", DEFAULT_HISTORY_BUFFER_SIZE, minimum=16
            ),
            max_concurrent_deliveries=_pos_int(
                "max_concurrent_deliveries", DEFAULT_MAX_CONCURRENT_DELIVERIES, minimum=1
            ),
            max_pending_deliveries=_pos_int(
                "max_pending_deliveries", DEFAULT_MAX_PENDING_DELIVERIES, minimum=16
            ),
            page_size=_pos_int("page_size", 50, minimum=1),
        )


def _derive_principal_key(access_token: AccessToken | None) -> str:
    """从 AccessToken 派生隔离主体键（确保跨 Bot 与跨用户订阅完全隔离）。"""
    if access_token is None:
        return "anonymous"
    bot_id = extract_bot_id(access_token) or ""
    sub = (access_token.subject or "").strip()
    cid = (access_token.client_id or "").strip()
    return f"bot={bot_id}|sub={sub}|cid={cid}"


def _truncate_utf8_str(text: str, max_bytes: int, *, suffix: str = "...") -> str:
    """按 UTF-8 字节预算安全截断字符串，保证不切碎多字节字符且不超出上限。"""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    body_limit = max_bytes - len(suffix_bytes)
    trimmed = raw[:body_limit].decode("utf-8", errors="ignore")
    return trimmed + suffix


def _serialize_bounded_event_body(
    *,
    event_id: str,
    subscription_id: str,
    name: str,
    timestamp: str,
    cursor: str | None,
    data: Mapping[str, Any],
    strict_wire_format: bool = False,
) -> bytes:
    """单次序列化单事件 JSON 载荷，超 256 KiB 时按预算优雅截断并严格守住 Schema 与字节上限。"""
    payload_data: dict[str, Any] = dict(data)
    if strict_wire_format:
        envelope: dict[str, Any] = {
            "eventId": event_id,
            "name": name,
            "timestamp": timestamp,
            "cursor": cursor,
            "data": payload_data,
        }
    else:
        envelope = {
            "type": "event",
            "eventId": event_id,
            "subscriptionId": subscription_id,
            "name": name,
            "timestamp": timestamp,
            "cursor": cursor,
            "data": payload_data,
        }
    raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) <= MAX_EVENT_PAYLOAD_BYTES:
        return raw

    payload_data["_truncated"] = True

    # 1. 优先收敛大列表字段（例如 approval_prompt.options），保留所有必填业务字段
    for key, val in list(payload_data.items()):
        if isinstance(val, list):
            payload_data[key] = [
                _truncate_utf8_str(str(item), 256) if isinstance(item, str) else item
                for item in val[:32]
            ]
    raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) <= MAX_EVENT_PAYLOAD_BYTES:
        return raw

    # 2. 按剩余 UTF-8 字节预算优雅裁剪大文本字段（优先保留尽可能多的有效文本内容）
    text_fields = [
        fn for fn in ("text", "summary", "detail", "title") if isinstance(payload_data.get(fn), str)
    ]
    if text_fields:
        skeleton = dict(payload_data)
        for fn in text_fields:
            skeleton[fn] = ""
        overhead = len(
            json.dumps(
                {**envelope, "data": skeleton}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        # 考虑 JSON 字符串转义可能带来少量膨胀，迭代收紧预算直至严格 <= 256 KiB
        budget = max(0, MAX_EVENT_PAYLOAD_BYTES - overhead - 64)
        for _ in range(4):
            if budget <= 0:
                for fn in text_fields:
                    payload_data[fn] = ""
            else:
                per_field = max(32, budget // len(text_fields))
                for fn in text_fields:
                    orig_val = data.get(fn)
                    if isinstance(orig_val, str):
                        payload_data[fn] = _truncate_utf8_str(orig_val, per_field)
            raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw) <= MAX_EVENT_PAYLOAD_BYTES:
                return raw
            # 若因转义字符膨胀超限，按超出比例收紧预算继续尝试
            budget = max(0, int(budget * MAX_EVENT_PAYLOAD_BYTES / max(1, len(raw))) - 128)

    # 3. 极端兜底：对全部字段安全限幅（保留全部必填键名），绝不突破 256 KiB 红线
    for cap_bytes in (1024, 256, 64, 16):
        for key, val in list(payload_data.items()):
            if isinstance(val, str):
                payload_data[key] = _truncate_utf8_str(val, cap_bytes)
            elif isinstance(val, list):
                payload_data[key] = []
        raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) <= MAX_EVENT_PAYLOAD_BYTES:
            return raw

    # 最后硬安全阀（理论上不可达，仅防御单条事件自带数万字段名）
    minimal_data: dict[str, Any] = {
        k: _truncate_utf8_str(str(payload_data[k]), 64)
        if isinstance(payload_data[k], str)
        else payload_data[k]
        for k in (
            "node_id",
            "bot_id",
            "message_id",
            "approval_id",
            "action",
            "title",
            "risk_level",
            "state",
            "decision",
            "source",
            "active_bot_id",
            "created_at_ms",
            "decided_at_ms",
            "ts_ms",
        )
        if k in payload_data
    }
    minimal_data["_truncated"] = True
    envelope["data"] = minimal_data
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _chmod_secure(path: Path, mode: int) -> None:
    """尽最大努力将包含 Webhook 签名密钥的目录或文件收紧为仅属主访问权限。"""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _atomic_write_subscriptions_json(path: Path, payload: Mapping[str, Any]) -> None:
    """使用同目录临时文件 + 0600 权限 + fsync + 原子替换落盘订阅数据。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_secure(path.parent, 0o700)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        _chmod_secure(tmp_path, 0o600)
        os.replace(tmp_path, path)
        _chmod_secure(path, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class McpEventManager:
    """BotBod MCP 2.0 事件目录、订阅台账与 Standard Webhooks 异步签名投递中枢。"""

    def __init__(
        self,
        core: HubCore,
        *,
        config: McpEventsConfig | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        catalog: Sequence[McpEventDefinition] | None = None,
        persistence_path: Path | str | None = None,
    ) -> None:
        self.core = core
        self.config = config or McpEventsConfig.from_hub_config(core.config)
        self._custom_transport = http_transport
        self._persistence_path: Path | None = (
            Path(persistence_path).expanduser() if persistence_path is not None else None
        )
        self._catalog: tuple[McpEventDefinition, ...] = (
            tuple(catalog) if catalog is not None else DEFAULT_MCP_EVENT_CATALOG
        )
        self._catalog_map: dict[str, McpEventDefinition] = {
            item.name: item for item in self._catalog
        }

        self._lock = threading.RLock()
        self._subscriptions: dict[str, McpEventSubscription] = {}
        self._history: deque[_RecordedMcpEvent] = deque(maxlen=self.config.history_buffer_size)
        self._epoch: str = secrets.token_hex(4)
        self._seq: int = 0
        self._closed: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._inflight_tasks: set[asyncio.Task[Any]] = set()

        # 若配置了受控持久化路径，冷启动时自动加载尚未过期的有效订阅
        self._load_persisted_subscriptions()

        # 附着到 HubCore 实时事件流（仅只读观察，零干扰南向网关与主对话链路）
        self._event_bus_cb_id: str | None = None
        self._attached: bool = False
        self._attach_core_sources()

    @property
    def persistence_path(self) -> Path | None:
        return self._persistence_path

    def _serialize_subscriptions_locked(self) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        for sub in self._subscriptions.values():
            entries.append(
                {
                    "subscription_id": sub.subscription_id,
                    "event_name": sub.event_name,
                    "arguments": dict(sub.arguments),
                    "url": sub.url,
                    "secret": sub.secret,
                    "principal_key": sub.principal_key,
                    "bot_id": sub.bot_id,
                    "created_at_ms": int(sub.created_at_ms),
                    "expires_at_ms": int(sub.expires_at_ms),
                    "refresh_before_ms": int(sub.refresh_before_ms),
                }
            )
        return {
            "schema_version": 1,
            "updated_at_ms": int(time.time() * 1000),
            "subscriptions": entries,
        }

    def _persist_subscriptions_locked(self) -> None:
        """在锁内将当前订阅台账原子落盘至 0600 文件（绝不在日志中输出 secret 明文）。"""
        path = self._persistence_path
        if path is None:
            return
        payload = self._serialize_subscriptions_locked()
        try:
            _atomic_write_subscriptions_json(path, payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "持久化 MCP 事件订阅失败（已隔离不影响内存态）: %s",
                mask_secrets(str(exc)),
            )

    def _load_persisted_subscriptions(self) -> None:
        """冷启动时从持久化文件安全恢复未过期订阅，自动跳过过期或损坏条目。"""
        path = self._persistence_path
        if path is None or not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "读取持久化 MCP 事件订阅文件失败，已跳过恢复: %s",
                mask_secrets(str(exc)),
            )
            return
        if not isinstance(raw, Mapping):
            return
        items = raw.get("subscriptions")
        if not isinstance(items, list):
            return

        now_ms = int(time.time() * 1000)
        dedup_by_key: dict[tuple[str, str | None, str, str, str], McpEventSubscription] = {}
        principal_counts: dict[str, int] = {}
        skipped_any = False

        for entry in items:
            if not isinstance(entry, Mapping):
                skipped_any = True
                continue
            try:
                sid = str(entry.get("subscription_id") or "").strip()
                event_name = str(entry.get("event_name") or "").strip()
                raw_args = entry.get("arguments")
                raw_url = str(entry.get("url") or "").strip()
                raw_secret = str(entry.get("secret") or "").strip()
                principal_key = str(entry.get("principal_key") or "").strip()
                raw_bot = entry.get("bot_id")
                bot_id = (
                    str(raw_bot).strip() if isinstance(raw_bot, str) and raw_bot.strip() else None
                )
                created_at = entry.get("created_at_ms")
                expires_at = entry.get("expires_at_ms")
                refresh_before = entry.get("refresh_before_ms")

                if (
                    not sid
                    or not event_name
                    or not principal_key
                    or not isinstance(raw_args, Mapping)
                    or isinstance(created_at, bool)
                    or not isinstance(created_at, int)
                    or isinstance(expires_at, bool)
                    or not isinstance(expires_at, int)
                    or isinstance(refresh_before, bool)
                    or not isinstance(refresh_before, int)
                ):
                    skipped_any = True
                    continue

                if expires_at <= now_ms:
                    skipped_any = True
                    continue

                event_def = self._catalog_map.get(event_name)
                if event_def is None:
                    skipped_any = True
                    continue

                args_dict = dict(raw_args)
                if find_forbidden_mic_key(args_dict) is not None:
                    skipped_any = True
                    continue
                if not event_def.input_validator.is_valid(args_dict):
                    skipped_any = True
                    continue

                clean_url = validate_webhook_url(
                    raw_url,
                    allow_insecure_http=self.config.allow_insecure_http,
                    allow_private_urls=self.config.allow_private_webhook_urls,
                    allowed_hosts=self.config.allowed_webhook_hosts,
                )
                parse_webhook_secret(raw_secret)

                candidate = McpEventSubscription(
                    subscription_id=sid,
                    event_name=event_name,
                    arguments=args_dict,
                    url=clean_url,
                    secret=raw_secret,
                    principal_key=principal_key,
                    bot_id=bot_id,
                    created_at_ms=created_at,
                    expires_at_ms=expires_at,
                    refresh_before_ms=refresh_before,
                )
                dkey = (
                    principal_key,
                    bot_id,
                    event_name,
                    json.dumps(
                        args_dict,
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    clean_url,
                )
                prev = dedup_by_key.get(dkey)
                if prev is None or candidate.expires_at_ms > prev.expires_at_ms:
                    if prev is not None:
                        skipped_any = True
                    dedup_by_key[dkey] = candidate
                else:
                    skipped_any = True
            except Exception:  # noqa: BLE001
                skipped_any = True
                continue

        # 先去重再按到期时间降序截断配额，防止重复旧记录挤掉最新的有效续订
        restored: dict[str, McpEventSubscription] = {}
        ordered_subs = sorted(
            dedup_by_key.values(), key=lambda item: item.expires_at_ms, reverse=True
        )
        for sub in ordered_subs:
            if len(restored) >= self.config.max_total_subscriptions:
                skipped_any = True
                break
            cur_p_cnt = principal_counts.get(sub.principal_key, 0)
            if cur_p_cnt >= self.config.max_subscriptions_per_principal:
                skipped_any = True
                continue
            restored[sub.subscription_id] = sub
            principal_counts[sub.principal_key] = cur_p_cnt + 1

        with self._lock:
            self._subscriptions.update(restored)
            if skipped_any:
                self._persist_subscriptions_locked()

        if restored:
            logger.info("已从持久化存储恢复 %d 条有效 MCP 事件订阅", len(restored))

    def _attach_core_sources(self) -> None:
        with self._lock:
            if self._attached or self._closed:
                return
            self._event_bus_cb_id = self.core.event_bus.add_callback(
                self._on_hub_event,
                event_types=("agent_status", "approval_prompt", "bot_switched"),
            )
            self.core.voice_inbox.add_message_listener(self._on_voice_inbox_message)
            if callable(getattr(self.core, "add_approval_resolved_listener", None)):
                self.core.add_approval_resolved_listener(self._on_approval_resolved)
            self._attached = True

    def _detach_core_sources(self) -> None:
        with self._lock:
            if not self._attached:
                return
            cb_id = self._event_bus_cb_id
            self._event_bus_cb_id = None
            self._attached = False
        if cb_id is not None:
            with contextlib.suppress(Exception):
                self.core.event_bus.remove_callback(cb_id)
        with contextlib.suppress(Exception):
            self.core.voice_inbox.remove_message_listener(self._on_voice_inbox_message)
        if callable(getattr(self.core, "remove_approval_resolved_listener", None)):
            with contextlib.suppress(Exception):
                self.core.remove_approval_resolved_listener(self._on_approval_resolved)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def subscription_count(self) -> int:
        with self._lock:
            self._purge_expired_locked()
            return len(self._subscriptions)

    def _capture_loop(self) -> asyncio.AbstractEventLoop | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with self._lock:
                return self._loop
        with self._lock:
            self._loop = loop
        return loop

    def _get_http_client(self) -> httpx.AsyncClient:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        need_rebuild = (
            self._client is None
            or self._client.is_closed
            or (
                running is not None
                and self._client_loop is not None
                and self._client_loop is not running
            )
            or (self._client_loop is not None and self._client_loop.is_closed())
        )
        if need_rebuild:
            transport = (
                self._custom_transport
                if self._custom_transport is not None
                else _SsrfSafeHttpTransport(
                    allow_private_urls=self.config.allow_private_webhook_urls,
                    allowed_hosts=self.config.allowed_webhook_hosts,
                )
            )
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.webhook_timeout_s),
                follow_redirects=False,  # 严防通过 3xx 重定向绕过 SSRF 校验
                trust_env=False,
                transport=transport,
            )
            self._client_loop = running
        assert self._client is not None
        return self._client

    def _get_semaphore(self) -> asyncio.Semaphore:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if (
            self._semaphore is None
            or (
                running is not None
                and self._semaphore_loop is not None
                and self._semaphore_loop is not running
            )
            or (self._semaphore_loop is not None and self._semaphore_loop.is_closed())
        ):
            self._semaphore = asyncio.Semaphore(self.config.max_concurrent_deliveries)
            self._semaphore_loop = running
        return self._semaphore

    def _purge_expired_locked(self, now_ms: int | None = None) -> None:
        cur = int(time.time() * 1000) if now_ms is None else now_ms
        expired_ids = [sid for sid, sub in self._subscriptions.items() if sub.is_expired(cur)]
        if not expired_ids:
            return
        for sid in expired_ids:
            self._subscriptions.pop(sid, None)
        self._persist_subscriptions_locked()

    def _record_audit(
        self,
        *,
        command: str,
        params: Mapping[str, Any],
        final: str,
        reason: str,
    ) -> None:
        ledger = getattr(self.core, "ledger", None)
        if ledger is None:
            return
        try:
            ledger.append(
                command=command,
                params=dict(params),
                layer1="allow" if final == "allow" else "block",
                layer2="allow" if final == "allow" else "block",
                final=final,
                reason=mask_secrets(reason),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 MCP Events 审计账本失败: %s", mask_secrets(str(exc)))

    def _is_bot_authorized_for_node(self, node_id: str | None, bot_id: str | None) -> bool:
        """与 /mcp 物理工具一致的跨 Bot 私有设备白名单隔离判定。"""
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        if not clean_node:
            return True
        device = self.core.registry.get_device(clean_node)
        if device is None or device.unregistered:
            return True
        if not device.allowed_bots and not getattr(device, "allowed_bots_restricted", False):
            return True
        return bool(bot_id and bot_id in device.allowed_bots)

    # ------------------------------------------------------------------
    # JSON-RPC 扩展方法业务实现：events/list / subscribe / unsubscribe
    # ------------------------------------------------------------------

    def get_extension_settings(self) -> dict[str, Any]:
        """构造 ServerCapabilities.extensions 中 MCP Events 扩展的能力元数据。"""
        return {
            "version": MCP_EVENTS_PROTOCOL_VERSION,
            "deliveryModes": ["webhook"],
            "webhookSignature": {
                "standard": "standard-webhooks",
                "algorithm": "hmac-sha256",
                "headers": [
                    "webhook-id",
                    "webhook-timestamp",
                    "webhook-signature",
                    "X-MCP-Subscription-Id",
                ],
            },
            "defaultTtlMs": self.config.default_ttl_ms,
            "maxTtlMs": self.config.max_ttl_ms,
            "maxSubscriptionsPerPrincipal": self.config.max_subscriptions_per_principal,
        }

    def list_events(self, *, cursor: str | None = None) -> dict[str, Any]:
        """实现 `events/list`：返回全部物理硬件标准事件目录（支持游标分页）。"""
        offset = 0
        if cursor is not None:
            clean_cur = str(cursor).strip()
            match = _LIST_CURSOR_RE.fullmatch(clean_cur)
            if not match:
                raise MCPError(INVALID_PARAMS, f"非法的 events/list 分页游标: {cursor!r}")
            offset = int(match.group(1))
            if offset < 0 or offset > len(self._catalog):
                raise MCPError(INVALID_PARAMS, f"分页游标越界: {cursor!r}")

        page_size = max(1, self.config.page_size)
        slice_items = self._catalog[offset : offset + page_size]
        result: dict[str, Any] = {
            "events": [item.to_wire_dict() for item in slice_items],
        }
        next_offset = offset + len(slice_items)
        if next_offset < len(self._catalog):
            result["nextCursor"] = f"evpage_{next_offset}"
        return result

    async def subscribe(
        self,
        params: EventsSubscribeParams,
        *,
        access_token: AccessToken | None = None,
    ) -> dict[str, Any]:
        """实现 `events/subscribe`：校验入参、权限、SSRF 与密钥后创建或续期 Webhook 订阅。"""
        self._capture_loop()
        if self.closed:
            raise MCPError(INTERNAL_ERROR, "MCP 事件引擎已关闭")

        event_def = self._catalog_map.get(params.name)
        if event_def is None:
            raise MCPError(
                INVALID_PARAMS,
                f"不支持的事件类型: {params.name}",
                data={"code": "UNKNOWN_EVENT", "name": params.name},
            )

        # 1. 递归禁止远程静默开麦违禁参数
        forbidden_mic = find_forbidden_mic_key(params.arguments)
        if forbidden_mic is not None:
            self._record_audit(
                command="events/subscribe",
                params={"name": params.name, "forbidden_key": forbidden_mic},
                final="block",
                reason=f"严禁远程静默开麦：events/subscribe 检测到禁止字段 {forbidden_mic}",
            )
            raise MCPError(
                INVALID_PARAMS,
                f"严禁远程静默开麦：检测到禁止参数字段 {forbidden_mic}",
                data={"code": "MIC_REMOTE_ACTIVATION_FORBIDDEN"},
            )

        # 2. 按事件目录 Draft202012 inputSchema 严格校验订阅过滤参数
        schema_errors = sorted(
            event_def.input_validator.iter_errors(params.arguments),
            key=lambda e: (list(str(p) for p in e.path), e.message),
        )
        if schema_errors:
            first_err = schema_errors[0]
            raise MCPError(
                INVALID_PARAMS,
                f"事件 {params.name} 订阅过滤参数不符合 inputSchema: {first_err.message}",
            )

        # 3. 绑定认证主体与跨 Bot 私有设备权限核验
        token = access_token if access_token is not None else get_access_token()
        bot_id = extract_bot_id(token) if token is not None else None
        principal_key = _derive_principal_key(token)

        raw_node = params.arguments.get("node_id")
        target_node = raw_node.strip() if isinstance(raw_node, str) and raw_node.strip() else None
        if target_node is not None and not self._is_bot_authorized_for_node(target_node, bot_id):
            self._record_audit(
                command="events/subscribe",
                params={"name": params.name, "node_id": target_node, "bot_id": bot_id},
                final="block",
                reason=f"Bot {bot_id or '<anonymous>'} 无权订阅私有设备 {target_node} 事件",
            )
            raise MCPError(
                INVALID_PARAMS,
                f"Bot {bot_id or '<anonymous>'} 无权订阅设备 {target_node} 的事件",
                data={"code": "POLICY_DENIED", "node_id": target_node},
            )

        # 4. 校验 Webhook 回调地址（SSRF 防护）与 Standard Webhooks 签名密钥（whsec_...）
        try:
            clean_url = validate_webhook_url(
                params.delivery.url,
                allow_insecure_http=self.config.allow_insecure_http,
                allow_private_urls=self.config.allow_private_webhook_urls,
                allowed_hosts=self.config.allowed_webhook_hosts,
            )
            parse_webhook_secret(params.delivery.secret)
        except ValueError as exc:
            raise MCPError(INVALID_PARAMS, mask_secrets(str(exc))) from None

        # 5. 校验可选 ttlMs 与 cursor
        if params.ttl_ms is not None:
            if isinstance(params.ttl_ms, bool) or not isinstance(params.ttl_ms, int):
                raise MCPError(INVALID_PARAMS, "ttlMs 必须为正整数毫秒值")
            if params.ttl_ms < MIN_SUBSCRIPTION_TTL_MS or params.ttl_ms > self.config.max_ttl_ms:
                raise MCPError(
                    INVALID_PARAMS,
                    f"ttlMs 必须在 [{MIN_SUBSCRIPTION_TTL_MS}, "
                    f"{self.config.max_ttl_ms}] 毫秒范围内",
                )
            effective_ttl_ms = params.ttl_ms
        else:
            effective_ttl_ms = min(self.config.default_ttl_ms, self.config.max_ttl_ms)

        requested_cursor_epoch: str | None = None
        requested_cursor_seq: int | None = None
        if params.cursor is not None and params.cursor.strip():
            try:
                requested_cursor_epoch, requested_cursor_seq = _parse_cursor(params.cursor)
            except ValueError as exc:
                raise MCPError(INVALID_PARAMS, str(exc)) from None

        # 6. 判断是续期已有订阅还是创建新订阅（挑战前先做一次快速前置预检）
        existing_sid = (
            params.subscription_id.strip()
            if isinstance(params.subscription_id, str) and params.subscription_id.strip()
            else None
        )
        now_ms = int(time.time() * 1000)

        is_renewal = existing_sid is not None
        sub_id = existing_sid or f"sub_{uuid.uuid4().hex[:24]}"
        canonical_args = json.dumps(
            dict(params.arguments), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )

        def _find_duplicate_ids_locked() -> list[str]:
            return [
                item_id
                for item_id, item in self._subscriptions.items()
                if item.principal_key == principal_key
                and item.bot_id == bot_id
                and item.event_name == params.name
                and item.url == clean_url
                and json.dumps(
                    dict(item.arguments),
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                == canonical_args
            ]

        with self._lock:
            self._purge_expired_locked(now_ms)
            if is_renewal:
                existing_sub = self._subscriptions.get(sub_id)
                if existing_sub is None or existing_sub.principal_key != principal_key:
                    raise MCPError(
                        INVALID_PARAMS,
                        "Subscription not found",
                        data={"code": "SUBSCRIPTION_NOT_FOUND", "subscriptionId": sub_id},
                    )
                if existing_sub.event_name != params.name:
                    raise MCPError(
                        INVALID_PARAMS,
                        f"续期事件类型不匹配：期望 {existing_sub.event_name}，实际 {params.name}",
                    )
            else:
                dup_ids = _find_duplicate_ids_locked()
                effective_total = len(self._subscriptions) - len(dup_ids)
                if effective_total >= self.config.max_total_subscriptions:
                    raise MCPError(INTERNAL_ERROR, "服务端 MCP 事件订阅总数已达上限")
                principal_count = sum(
                    1
                    for item in self._subscriptions.values()
                    if item.principal_key == principal_key
                ) - len(dup_ids)
                if principal_count >= self.config.max_subscriptions_per_principal:
                    raise MCPError(
                        INVALID_PARAMS,
                        "当前主体活跃事件订阅数量已达配额上限，请先退订闲置订阅",
                    )

        # 7. 若配置或客户端显式开启回调挑战验证，则先完成 SEP-3415 签名挑战握手
        should_verify = bool(self.config.verify_webhook_challenge or params.delivery.verify is True)
        if should_verify:
            await self._perform_verification_challenge(
                subscription_id=sub_id,
                url=clean_url,
                secret=params.delivery.secret.strip(),
            )

        # 8. 原子写入或刷新订阅记录（在锁内二次校验关闭态、并发配额并按落盘时刻计算 TTL）
        replay_events: list[_RecordedMcpEvent] = []
        truncated = False
        commit_now_ms = int(time.time() * 1000)
        expires_at_ms = commit_now_ms + effective_ttl_ms
        refresh_before_ms = commit_now_ms + max(
            MIN_SUBSCRIPTION_TTL_MS // 2, int(effective_ttl_ms * DEFAULT_REFRESH_RATIO)
        )
        with self._lock:
            if self._closed:
                raise MCPError(INTERNAL_ERROR, "MCP 事件引擎已关闭")
            self._purge_expired_locked(commit_now_ms)
            if is_renewal:
                target_sub = self._subscriptions.get(sub_id)
                if target_sub is None or target_sub.principal_key != principal_key:
                    raise MCPError(
                        INVALID_PARAMS,
                        "Subscription not found",
                        data={"code": "SUBSCRIPTION_NOT_FOUND", "subscriptionId": sub_id},
                    )
                if target_sub.event_name != params.name:
                    raise MCPError(
                        INVALID_PARAMS,
                        f"续期事件类型不匹配：期望 {target_sub.event_name}，实际 {params.name}",
                    )
                target_sub.arguments = dict(params.arguments)
                target_sub.url = clean_url
                target_sub.secret = params.delivery.secret.strip()
                target_sub.expires_at_ms = expires_at_ms
                target_sub.refresh_before_ms = refresh_before_ms
                active_sub = target_sub
            else:
                # 幂等替换同键旧订阅，防止提前续订未传 subscriptionId 引发双投
                dup_ids = _find_duplicate_ids_locked()
                effective_total = len(self._subscriptions) - len(dup_ids)
                if effective_total >= self.config.max_total_subscriptions:
                    raise MCPError(INTERNAL_ERROR, "服务端 MCP 事件订阅总数已达上限")
                principal_count = sum(
                    1
                    for item in self._subscriptions.values()
                    if item.principal_key == principal_key
                ) - len(dup_ids)
                if principal_count >= self.config.max_subscriptions_per_principal:
                    raise MCPError(
                        INVALID_PARAMS,
                        "当前主体活跃事件订阅数量已达配额上限，请先退订闲置订阅",
                    )
                for old_id in dup_ids:
                    self._subscriptions.pop(old_id, None)
                active_sub = McpEventSubscription(
                    subscription_id=sub_id,
                    event_name=params.name,
                    arguments=dict(params.arguments),
                    url=clean_url,
                    secret=params.delivery.secret.strip(),
                    principal_key=principal_key,
                    bot_id=bot_id,
                    created_at_ms=commit_now_ms,
                    expires_at_ms=expires_at_ms,
                    refresh_before_ms=refresh_before_ms,
                )
                self._subscriptions[sub_id] = active_sub

            self._persist_subscriptions_locked()
            current_cursor = _format_cursor(self._seq, epoch=self._epoch)
            if requested_cursor_seq is not None:
                if requested_cursor_epoch is not None and requested_cursor_epoch != self._epoch:
                    # 跨进程/重启前的旧纪元游标：历史已丢失，诚实返回 truncated=True
                    truncated = True
                elif requested_cursor_seq > self._seq:
                    # 重启序号归零后收到超前游标：历史窗口已不可恢复
                    truncated = True
                elif not self._history:
                    if requested_cursor_seq > 0 or self._seq > 0:
                        truncated = True
                else:
                    oldest_seq = self._history[0].seq
                    if requested_cursor_seq < oldest_seq - 1:
                        truncated = True
                    for item in self._history:
                        if item.seq > requested_cursor_seq and self._matches_subscription(
                            active_sub, item
                        ):
                            replay_events.append(item)

        self._record_audit(
            command="events/subscribe",
            params={
                "subscription_id": sub_id,
                "name": params.name,
                "node_id": target_node,
                "bot_id": bot_id,
                "url": clean_url,
                "renewal": is_renewal,
                "ttl_ms": effective_ttl_ms,
            },
            final="allow",
            reason=f"{'续期' if is_renewal else '创建'} MCP 2.0 Webhook 事件订阅 {params.name}",
        )
        logger.info(
            "MCP 事件订阅生效 sub=%s name=%s bot=%s host=%s renewal=%s",
            sub_id,
            params.name,
            bot_id or "-",
            urlparse(clean_url).hostname or "-",
            is_renewal,
        )

        # 9. 异步回放游标之后的错失事件
        for item in replay_events:
            self._schedule_delivery(active_sub, item)

        return {
            "id": sub_id,
            "subscriptionId": sub_id,
            "name": params.name,
            "status": "active",
            "delivery": {
                "mode": "webhook",
                "url": clean_url,
            },
            "cursor": current_cursor,
            "expiresAt": _utc_iso(expires_at_ms),
            "refreshBefore": _utc_iso(refresh_before_ms),
            "truncated": truncated,
        }

    async def unsubscribe(
        self,
        params: EventsUnsubscribeParams,
        *,
        access_token: AccessToken | None = None,
    ) -> dict[str, Any]:
        """实现 `events/unsubscribe`：支持按 subscriptionId 或按 name+arguments+delivery 退订。"""
        token = access_token if access_token is not None else get_access_token()
        principal_key = _derive_principal_key(token)
        bot_id = extract_bot_id(token) if token is not None else None
        sid = (params.subscription_id or "").strip()

        with self._lock:
            self._purge_expired_locked()
            if sid:
                existing = self._subscriptions.get(sid)
                if existing is None or existing.principal_key != principal_key:
                    raise MCPError(
                        INVALID_PARAMS,
                        "Subscription not found",
                        data={"code": "SUBSCRIPTION_NOT_FOUND", "subscriptionId": sid},
                    )
                removed = self._subscriptions.pop(sid)
            elif params.name and params.name.strip():
                target_name = params.name.strip()
                target_args = dict(params.arguments or {})
                target_url = ""
                if isinstance(params.delivery, Mapping):
                    target_url = str(
                        params.delivery.get("url")
                        or params.delivery.get("callbackUrl")
                        or params.delivery.get("callback_url")
                        or ""
                    ).strip()
                matched_sid: str | None = None
                for cand_id, cand in self._subscriptions.items():
                    if cand.principal_key != principal_key or cand.event_name != target_name:
                        continue
                    if target_url and cand.url != target_url:
                        continue
                    if params.arguments is not None and cand.arguments != target_args:
                        continue
                    matched_sid = cand_id
                    break
                if matched_sid is None:
                    raise MCPError(
                        INVALID_PARAMS,
                        "Subscription not found",
                        data={"code": "SUBSCRIPTION_NOT_FOUND", "name": target_name},
                    )
                sid = matched_sid
                removed = self._subscriptions.pop(matched_sid)
            else:
                raise MCPError(
                    INVALID_PARAMS,
                    "events/unsubscribe 必须提供 subscriptionId 或 name 参数",
                )
            self._persist_subscriptions_locked()

        self._record_audit(
            command="events/unsubscribe",
            params={
                "subscription_id": sid,
                "name": removed.event_name,
                "bot_id": bot_id,
            },
            final="allow",
            reason=f"注销 MCP 2.0 Webhook 事件订阅 {removed.event_name}",
        )
        return {
            "subscriptionId": sid,
            "unsubscribed": True,
        }

    def has_active_subscription(
        self,
        *,
        bot_id: str | None = None,
        event_name: str | None = "hardware.voice_message",
        node_id: str | None = None,
    ) -> bool:
        """只读查询是否存在匹配的未过期 MCP 2.0 活跃事件订阅。"""
        clean_bot = bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        with self._lock:
            if self._closed:
                return False
            self._purge_expired_locked()
            for sub in self._subscriptions.values():
                if event_name and sub.event_name != event_name:
                    continue
                if clean_bot is not None and sub.bot_id != clean_bot:
                    continue
                arg_node = sub.arguments.get("node_id")
                if (
                    clean_node is not None
                    and isinstance(arg_node, str)
                    and arg_node.strip()
                    and arg_node.strip() != clean_node
                ):
                    continue
                return True
            return False

    def list_subscriptions_summary(self, *, bot_id: str | None = None) -> list[dict[str, Any]]:
        """返回脱敏的活跃订阅摘要列表（供观测、诊断与控制台展示，绝不含 secret）。"""
        with self._lock:
            self._purge_expired_locked()
            items = list(self._subscriptions.values())
        return [item.to_safe_summary() for item in items if bot_id is None or item.bot_id == bot_id]

    # ------------------------------------------------------------------
    # SEP-3415 Webhook 回调挑战握手
    # ------------------------------------------------------------------

    async def _perform_verification_challenge(
        self,
        *,
        subscription_id: str,
        url: str,
        secret: str,
    ) -> None:
        """发送带 Standard Webhooks 签名的单次 challenge 验证并恒定时间核对回显。"""
        verify_type = (self.config.verification_event_type or VERIFICATION_EVENT_TYPE).strip()
        if verify_type == "verification":
            challenge = secrets.token_urlsafe(32)
            verify_payload: dict[str, Any] = {
                "type": "verification",
                "challenge": challenge,
            }
            verify_msg_id = f"verify_{uuid.uuid4().hex}"
        else:
            challenge = f"chn_{secrets.token_hex(16)}"
            verify_payload = {
                "type": verify_type,
                "challenge": challenge,
                "subscriptionId": subscription_id,
            }
            verify_msg_id = f"msg_verify_{uuid.uuid4().hex[:16]}"
        body_bytes = json.dumps(
            verify_payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = build_standard_webhook_headers(
            subscription_id=subscription_id,
            secret=secret,
            raw_body=body_bytes,
            webhook_id=verify_msg_id,
        )
        client = self._get_http_client()
        try:
            resp = await client.post(url, content=body_bytes, headers=headers)
        except Exception as exc:  # noqa: BLE001
            if _is_ssrf_blocked_exception(exc):
                raise MCPError(INVALID_PARAMS, mask_secrets(str(exc))) from None
            raise MCPError(
                INVALID_PARAMS,
                f"Webhook 回调挑战验证连接失败: {mask_secrets(str(exc))}",
                data={"code": "WEBHOOK_VERIFICATION_FAILED"},
            ) from None

        if not (200 <= resp.status_code < 300):
            logger.warning(
                "MCP Webhook 回调挑战验证被拒 sub=%s status=%d",
                subscription_id,
                resp.status_code,
            )
            raise MCPError(
                INVALID_PARAMS,
                f"Webhook 回调挑战验证返回非 2xx 状态码 ({resp.status_code})",
                data={"code": "WEBHOOK_VERIFICATION_FAILED", "status": resp.status_code},
            )
        try:
            resp_json = resp.json()
        except Exception:  # noqa: BLE001
            raise MCPError(
                INVALID_PARAMS,
                "Webhook 回调挑战响应不是合法 JSON",
                data={"code": "WEBHOOK_VERIFICATION_FAILED"},
            ) from None

        echoed = resp_json.get("challenge") if isinstance(resp_json, Mapping) else None
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
            raise MCPError(
                INVALID_PARAMS,
                "Webhook 回调挑战响应缺少匹配的 challenge 字段",
                data={"code": "WEBHOOK_VERIFICATION_FAILED"},
            )
        logger.info(
            "MCP Webhook 回调挑战验证通过 sub=%s type=%s status=%d",
            subscription_id,
            verify_type,
            resp.status_code,
        )

    # ------------------------------------------------------------------
    # HubCore 实时事件捕获与过滤匹配
    # ------------------------------------------------------------------

    def _on_voice_inbox_message(self, msg: VoiceInboxMessage) -> None:
        """监听用户主动按键说话落入 voice_inbox 的消息，发布 hardware.voice_message 事件。"""
        data = {
            "message_id": msg.message_id,
            "node_id": msg.node_id,
            "bot_id": msg.bot_id,
            "session_id": msg.session_id,
            "turn_id": msg.turn_id,
            "task_id": msg.task_id,
            "text": msg.text,
            "created_at_ms": msg.created_at_ms,
        }
        self._publish_mcp_event(
            name="hardware.voice_message",
            node_id=msg.node_id,
            bot_id=msg.bot_id,
            data=data,
            ts_ms=msg.created_at_ms,
        )

    def _on_hub_event(self, event: HubEvent) -> None:
        """将中枢事件总线的设备状态、脱敏审批发起与 Bot 切换投影为 MCP 2.0 标准事件。"""
        payload = dict(event.payload or {})
        if event.event_type == "agent_status":
            if not event.node_id:
                return
            state_val = str(payload.get("state") or "").strip()
            if not state_val:
                return
            self._publish_mcp_event(
                name="hardware.device_status",
                node_id=event.node_id,
                bot_id=event.bot_id,
                data={
                    "node_id": event.node_id,
                    "bot_id": event.bot_id,
                    "state": state_val,
                    "detail": str(payload.get("detail") or ""),
                    "session_id": event.session_id,
                    "turn_id": event.turn_id,
                    "ts_ms": event.ts_ms,
                },
                ts_ms=event.ts_ms,
            )
            return

        if event.event_type == "approval_prompt":
            if not event.node_id:
                return
            approval_id = str(payload.get("approval_id") or "").strip()
            if not approval_id:
                return
            # 安全红线：强制剥离一次性防伪令牌 nonce_token，严防远端伪造物理审批回执
            raw_opts = payload.get("options")
            safe_opts = (
                [str(item) for item in raw_opts]
                if isinstance(raw_opts, Sequence) and not isinstance(raw_opts, (str, bytes))
                else None
            )
            self._publish_mcp_event(
                name="hardware.approval_prompt",
                node_id=event.node_id,
                bot_id=event.bot_id,
                data={
                    "approval_id": approval_id,
                    "interaction_id": payload.get("interaction_id"),
                    "node_id": event.node_id,
                    "bot_id": event.bot_id,
                    "action": str(payload.get("action") or ""),
                    "title": str(payload.get("title") or ""),
                    "summary": str(payload.get("summary") or ""),
                    "risk_level": str(payload.get("risk_level") or "medium"),
                    "ttl_seconds": payload.get("ttl_seconds"),
                    "expires_at_ms": payload.get("expires_at_ms"),
                    "options": safe_opts,
                    "approval_strategy": payload.get("approval_strategy"),
                },
                ts_ms=event.ts_ms,
            )
            return

        if event.event_type == "bot_switched":
            if not event.node_id:
                return
            active_bot = str(payload.get("active_bot_id") or event.bot_id or "").strip()
            if not active_bot:
                return
            self._publish_mcp_event(
                name="hardware.bot_switched",
                node_id=event.node_id,
                bot_id=active_bot,
                data={
                    "node_id": event.node_id,
                    "active_bot_id": active_bot,
                    "previous_bot_id": payload.get("previous_bot_id"),
                    "reason": str(payload.get("reason") or "manual"),
                    "ts_ms": event.ts_ms,
                },
                ts_ms=event.ts_ms,
            )

    def _on_approval_resolved(self, info: dict[str, Any]) -> None:
        """监听物理审批裁决脱敏终态，发布 hardware.approval_resolved 事件。"""
        node_id = str(info.get("node_id") or "").strip()
        approval_id = str(info.get("approval_id") or "").strip()
        if not node_id or not approval_id:
            return
        bot_id = str(info.get("bot_id")).strip() if info.get("bot_id") else None
        decided_ms = int(info.get("decided_at_ms") or int(time.time() * 1000))
        self._publish_mcp_event(
            name="hardware.approval_resolved",
            node_id=node_id,
            bot_id=bot_id,
            data={
                "approval_id": approval_id,
                "interaction_id": info.get("interaction_id"),
                "node_id": node_id,
                "bot_id": bot_id,
                "decision": str(info.get("decision") or ""),
                "source": str(info.get("source") or ""),
                "selected_option_index": info.get("selected_option_index"),
                "selected_option_label": info.get("selected_option_label"),
                "decided_at_ms": decided_ms,
            },
            ts_ms=decided_ms,
        )

    def _matches_subscription(
        self,
        sub: McpEventSubscription,
        event: _RecordedMcpEvent,
    ) -> bool:
        """判定某条标准事件是否同时满足订阅过滤条件与跨 Bot/设备安全隔离边界。"""
        if sub.event_name != event.name:
            return False

        # 1. 跨设备白名单隔离（严防向无权访问的 Bot 或匿名令牌泄露私有设备事件）
        if not self._is_bot_authorized_for_node(event.node_id, sub.bot_id):
            return False

        # 2. 跨 Bot 主体隔离
        if event.name == "hardware.voice_message":
            # 语音信箱消息强绑定目标 Bot，匿名令牌与异 Bot 一律不可窃听
            if not sub.bot_id or event.bot_id != sub.bot_id:
                return False
        elif event.name == "hardware.bot_switched":
            if sub.bot_id:
                prev_bot = event.data.get("previous_bot_id")
                active_bot = event.data.get("active_bot_id")
                if sub.bot_id not in {active_bot, prev_bot}:
                    return False
            else:
                return False
        else:
            # 设备状态 / 审批事件：若事件绑定了具体 bot_id，仅投递给同 bot_id 订阅者
            # （当设备未指定特定 bot_id 时允许有设备权限的订阅者接收）
            if event.bot_id:
                if not sub.bot_id or sub.bot_id != event.bot_id:
                    return False

        # 3. 用户订阅过滤参数精确匹配
        arg_node = sub.arguments.get("node_id")
        if isinstance(arg_node, str) and arg_node.strip() and event.node_id != arg_node.strip():
            return False

        if event.name == "hardware.device_status":
            allowed_states = sub.arguments.get("states")
            if allowed_states and event.data.get("state") not in set(allowed_states):
                return False
        elif event.name == "hardware.approval_prompt":
            allowed_risks = sub.arguments.get("risk_levels")
            if allowed_risks and event.data.get("risk_level") not in set(allowed_risks):
                return False
        elif event.name == "hardware.approval_resolved":
            allowed_decisions = sub.arguments.get("decisions")
            if allowed_decisions and event.data.get("decision") not in set(allowed_decisions):
                return False

        return True

    def _publish_mcp_event(
        self,
        *,
        name: str,
        node_id: str | None,
        bot_id: str | None,
        data: dict[str, Any],
        ts_ms: int | None = None,
    ) -> None:
        now_ms = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
        with self._lock:
            if self._closed:
                return
            self._seq += 1
            recorded = _RecordedMcpEvent(
                seq=self._seq,
                epoch=self._epoch,
                event_id=f"evt_{uuid.uuid4().hex[:24]}",
                name=name,
                timestamp=_utc_iso(now_ms),
                node_id=node_id,
                bot_id=bot_id,
                data=dict(data),
            )
            self._history.append(recorded)
            self._purge_expired_locked()
            matched_subs = [
                sub
                for sub in self._subscriptions.values()
                if self._matches_subscription(sub, recorded)
            ]

        for sub in matched_subs:
            self._schedule_delivery(sub, recorded)

    def _schedule_delivery(
        self,
        sub: McpEventSubscription,
        event: _RecordedMcpEvent,
    ) -> None:
        """线程安全地将单条 Standard Webhooks 投递调度至事件循环异步执行。"""
        with self._lock:
            if self._closed:
                return
            saved_loop = self._loop

        def _spawn() -> None:
            with self._lock:
                if self._closed:
                    return
                if len(self._inflight_tasks) >= self.config.max_pending_deliveries:
                    live_sub = self._subscriptions.get(sub.subscription_id)
                    if live_sub is not None:
                        live_sub.failed_count += 1
                        live_sub.last_error = "delivery_queue_full"
                    logger.warning(
                        "MCP Webhook 在途投递队列已满 (%d)，已触发背压丢弃 (sub=%s)",
                        self.config.max_pending_deliveries,
                        sub.subscription_id,
                    )
                    return
                task = asyncio.create_task(
                    self._deliver_webhook_with_retry(sub, event),
                    name=f"mcp-webhook-{sub.subscription_id}-{event.seq}",
                )
                self._inflight_tasks.add(task)
            task.add_done_callback(self._on_delivery_task_done)

        try:
            running = asyncio.get_running_loop()
            with self._lock:
                self._loop = running
            _spawn()
            return
        except RuntimeError:
            pass

        if saved_loop is not None and not saved_loop.is_closed() and saved_loop.is_running():
            with contextlib.suppress(RuntimeError):
                saved_loop.call_soon_threadsafe(_spawn)

    def _on_delivery_task_done(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._inflight_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning("MCP Webhook 异步投递任务异常已隔离: %s", mask_secrets(str(exc)))

    async def _deliver_webhook_with_retry(
        self,
        sub: McpEventSubscription,
        event: _RecordedMcpEvent,
    ) -> None:
        """执行带 Standard Webhooks 签名与指数退避重试的 HTTP POST 投递。"""
        # 重试期间保持同一 webhook-id，严格遵守 Standard Webhooks 幂等规范
        strict_wire = bool(self.config.strict_wire_format)
        webhook_id = event.event_id if strict_wire else f"msg_{uuid.uuid4().hex[:24]}"
        raw_body = _serialize_bounded_event_body(
            event_id=event.event_id,
            subscription_id=sub.subscription_id,
            name=event.name,
            timestamp=event.timestamp,
            cursor=event.cursor,
            data=event.data,
            strict_wire_format=strict_wire,
        )

        max_attempts = 1 + max(0, int(self.config.webhook_max_retries))
        sem = self._get_semaphore()

        async with sem:
            for attempt in range(max_attempts):
                with self._lock:
                    if self._closed:
                        return
                    live_sub = self._subscriptions.get(sub.subscription_id)
                    if live_sub is None or live_sub.is_expired():
                        return
                    target_url = live_sub.url
                    secret = live_sub.secret

                headers = build_standard_webhook_headers(
                    subscription_id=sub.subscription_id,
                    secret=secret,
                    raw_body=raw_body,
                    webhook_id=webhook_id,
                    timestamp=int(time.time()),
                )

                retry_delay = self.config.retry_base_delay_s * (2**attempt)
                should_retry = False
                try:
                    client = self._get_http_client()
                    resp = await client.post(target_url, content=raw_body, headers=headers)
                    status = int(resp.status_code)
                    if 200 <= status < 300:
                        with self._lock:
                            live_sub.delivered_count += 1
                            live_sub.last_delivery_status = status
                            live_sub.last_error = None
                        resp_preview = mask_secrets((resp.text or "").strip()[:180])
                        logger.info(
                            "MCP Webhook 投递回执 sub=%s event=%s name=%s "
                            "status=%d strict=%s body=%s",
                            sub.subscription_id,
                            event.event_id,
                            event.name,
                            status,
                            strict_wire,
                            resp_preview or "<empty>",
                        )
                        return

                    if status == 410:
                        # 接收端明确回报 410 Gone：自动清理失效订阅并同步持久化，杜绝无意义重发
                        with self._lock:
                            removed_sub = self._subscriptions.pop(sub.subscription_id, None)
                            if removed_sub is not None:
                                self._persist_subscriptions_locked()
                        logger.info(
                            "MCP Webhook 回调返回 410 Gone，已自动注销订阅 %s",
                            sub.subscription_id,
                        )
                        return

                    with self._lock:
                        live_sub.last_delivery_status = status
                        live_sub.last_error = f"HTTP {status}"

                    if status in _RETRYABLE_HTTP_STATUSES and (attempt + 1) < max_attempts:
                        retry_after = resp.headers.get("retry-after", "").strip()
                        if retry_after.isdigit():
                            retry_delay = min(10.0, max(0.01, float(int(retry_after))))
                        should_retry = True
                    else:
                        with self._lock:
                            live_sub.failed_count += 1
                        logger.warning(
                            "MCP Webhook 投递失败不再重试 (sub=%s status=%d)",
                            sub.subscription_id,
                            status,
                        )
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    err_text = mask_secrets(str(exc))
                    if _is_ssrf_blocked_exception(exc):
                        with self._lock:
                            live_sub.failed_count += 1
                            live_sub.last_error = err_text
                        logger.warning(
                            "MCP Webhook 投递触发 SSRF/DNS 防护拦截 (sub=%s): %s",
                            sub.subscription_id,
                            err_text,
                        )
                        return
                    with self._lock:
                        live_sub.last_error = err_text
                    if (attempt + 1) < max_attempts:
                        should_retry = True
                    else:
                        with self._lock:
                            live_sub.failed_count += 1
                        logger.warning(
                            "MCP Webhook 投递网络异常已耗尽重试 (sub=%s): %s",
                            sub.subscription_id,
                            err_text,
                        )
                        return

                if should_retry:
                    await asyncio.sleep(retry_delay)

    async def wait_for_deliveries(self, timeout_s: float = 5.0) -> bool:
        """等待当前所有在途 Webhook 投递任务完成（用于优雅停机与确定性测试断言）。"""
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while True:
            with self._lock:
                pending = [t for t in self._inflight_tasks if not t.done()]
            if not pending:
                return True
            remain = deadline - time.monotonic()
            if remain <= 0:
                return False
            await asyncio.wait(pending, timeout=min(remain, 0.25))

    async def aclose(self) -> None:
        """幂等关闭事件引擎：注销监听、取消在途投递任务并释放 HTTP 连接池。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            tasks = list(self._inflight_tasks)
            self._inflight_tasks.clear()
            self._subscriptions.clear()
            client = self._client
            self._client = None
            self._client_loop = None
            self._semaphore = None
            self._semaphore_loop = None

        self._detach_core_sources()
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


# =====================================================================
# mcp==2.3.0 原生 SEP-2133 Extension 插件实现
# =====================================================================


class McpEventsExtension(Extension):
    """注册 `io.modelcontextprotocol/events` 扩展并暴露 events/list|subscribe|unsubscribe。"""

    identifier = MCP_EVENTS_EXTENSION_ID

    def __init__(self, manager: McpEventManager) -> None:
        self._manager = manager

    @property
    def manager(self) -> McpEventManager:
        return self._manager

    def settings(self) -> dict[str, Any]:
        return self._manager.get_extension_settings()

    def methods(self) -> Sequence[MethodBinding]:
        return (
            MethodBinding(
                method="events/list",
                params_type=EventsListParams,
                handler=self._handle_list,
                protocol_versions=None,
            ),
            MethodBinding(
                method="events/subscribe",
                params_type=EventsSubscribeParams,
                handler=self._handle_subscribe,
                protocol_versions=None,
            ),
            MethodBinding(
                method="events/unsubscribe",
                params_type=EventsUnsubscribeParams,
                handler=self._handle_unsubscribe,
                protocol_versions=None,
            ),
        )

    async def _handle_list(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: EventsListParams,
    ) -> dict[str, Any]:
        del ctx
        return self._manager.list_events(cursor=params.cursor)

    async def _handle_subscribe(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: EventsSubscribeParams,
    ) -> dict[str, Any]:
        del ctx
        return await self._manager.subscribe(params)

    async def _handle_unsubscribe(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: EventsUnsubscribeParams,
    ) -> dict[str, Any]:
        del ctx
        return await self._manager.unsubscribe(params)


def get_or_create_mcp_event_manager(
    core: HubCore,
    *,
    config: McpEventsConfig | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    persistence_path: Path | str | None = None,
) -> McpEventManager:
    """获取或惰性创建挂载在 HubCore 上的唯一 McpEventManager 实例（复用且幂等）。"""
    existing = getattr(core, "mcp_events", None)
    if isinstance(existing, McpEventManager) and not existing.closed:
        if config is None and http_transport is None and persistence_path is None:
            return existing
        existing._detach_core_sources()
    manager = McpEventManager(
        core,
        config=config,
        http_transport=http_transport,
        persistence_path=persistence_path,
    )
    core.mcp_events = manager
    return manager


__all__ = [
    "DEFAULT_MCP_EVENT_CATALOG",
    "DEFAULT_MCP_EVENT_MAP",
    "DEFAULT_SUBSCRIPTION_TTL_MS",
    "MAX_EVENT_PAYLOAD_BYTES",
    "MAX_SUBSCRIPTION_TTL_MS",
    "MCP_EVENTS_EXTENSION_ID",
    "MCP_EVENTS_PROTOCOL_VERSION",
    "MCP_EVENTS_REQUIRED_SCOPE",
    "MCP_EVENT_METHODS",
    "MIN_SUBSCRIPTION_TTL_MS",
    "VERIFICATION_EVENT_TYPE",
    "EventsListParams",
    "EventsSubscribeParams",
    "EventsUnsubscribeParams",
    "McpEventDefinition",
    "McpEventManager",
    "McpEventSubscription",
    "McpEventsConfig",
    "McpEventsExtension",
    "WebhookDeliveryInput",
    "build_standard_webhook_headers",
    "get_or_create_mcp_event_manager",
    "parse_webhook_secret",
    "sign_standard_webhook",
    "validate_webhook_url",
    "verify_standard_webhook_signature",
]
