"""本地伴侣守护桥配置解析、零硬编码凭据合规守卫与前瞻拦截校验。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import inspect
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    MediaItem,
    MediaKind,
    TurnContext,
    redact_text,
)

DEFAULT_BOT_ID = "local-companion"
DEFAULT_SOCKET_PATH = "/run/botbod-companion/companion.sock"
ENV_SOCKET_PATH = "BOTBOD_LOCAL_COMPANION_SOCKET_PATH"

MIN_LINE_BYTES_LIMIT = 1024
MAX_LINE_BYTES_LIMIT = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_DATA_URI_RE = re.compile(
    r"^data:(?P<mime>[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)$"
)
# 匹配任意协议头，用于严格拦截除 unix:// 之外的所有 URI 协议
_ANY_SCHEME_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*)://")
# 匹配任意远程网络协议 URL，便于输出脱敏
_REMOTE_URL_RE = re.compile(
    r"(?i)(?:https?|wss?|ftp|ftps|tls|tcp|udp)://[^\s<>\"']+"
)
# 匹配无协议头的远程主机或域名地址（如 api.example.com、example.com:443/v1、127.0.0.1:8080）
_REMOTE_HOST_VALUE_RE = re.compile(
    r"(?i)^(?:"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?::\d{1,5})?(?:/[^\s]*)?"
    r"|(?:\d{1,3}\.){3}\d{1,3}:\d{1,5}(?:/[^\s]*)?"
    r"|localhost:\d{1,5}(?:/[^\s]*)?"
    r")$"
)
# 匹配常见裸露令牌前缀与授权头，忽略大小写
_FORBIDDEN_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:"
    r"(?:sk|pat|tok|sec|whsec)_[A-Za-z0-9_-]{6,}"
    r"|(?:xox[bpar]|xapp)-[A-Za-z0-9-]{6,}"
    r"|(?:bearer|basic)\s+[A-Za-z0-9._~+/=:-]{8,}"
    r")"
)

_FORBIDDEN_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "sdk_token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "bearer_token",
        "client_token",
        "session_token",
        "oauth_token",
        "oauthtoken",
        "o_auth_token",
        "api_key",
        "apikey",
        "x_api_key",
        "xapikey",
        "secret",
        "secret_key",
        "private_key",
        "client_secret",
        "signing_secret",
        "authorization",
        "password",
        "passwd",
        "credential",
        "credentials",
    }
)

_FORBIDDEN_REMOTE_ENDPOINT_KEYS: frozenset[str] = frozenset(
    {
        "api_url",
        "api_url_v2",
        "noise_host",
        "server_url",
        "base_url",
        "endpoint",
        "remote_url",
        "remote_host",
        "ws_url",
        "wss_url",
        "http_url",
        "https_url",
        "server_host",
        "custom_server_hosts",
        "control_plane",
        "cloud_url",
        "proxy_url",
        "http_proxy",
        "https_proxy",
    }
)

_ENV_PREFIX = "BOTBOD_LOCAL_COMPANION_"

_FORBIDDEN_ENV_CREDENTIAL_VARS: tuple[str, ...] = (
    "BOTBOD_LOCAL_COMPANION_TOKEN",
    "BOTBOD_LOCAL_COMPANION_SDK_TOKEN",
    "BOTBOD_LOCAL_COMPANION_ACCESS_TOKEN",
    "BOTBOD_LOCAL_COMPANION_API_KEY",
    "BOTBOD_LOCAL_COMPANION_SECRET",
)

_FORBIDDEN_ENV_REMOTE_VARS: tuple[str, ...] = (
    "BOTBOD_LOCAL_COMPANION_API_URL",
    "BOTBOD_LOCAL_COMPANION_BASE_URL",
    "BOTBOD_LOCAL_COMPANION_SERVER_HOST",
    "BOTBOD_LOCAL_COMPANION_ENDPOINT",
)

MediaBytesResolver = Callable[[MediaItem], bytes | Awaitable[bytes]]

_MIME_DEFAULT_FILENAME: dict[str, str] = {
    "image/jpeg": "image.jpg",
    "image/png": "image.png",
    "image/gif": "image.gif",
    "image/webp": "image.webp",
}


def redact_companion_text(text: str) -> str:
    """叠加于公共脱敏器之上，对裸露凭据令牌与外部远程地址进行强制掩码。"""
    if not text:
        return text
    sanitized = _REMOTE_URL_RE.sub("***", text)
    sanitized = redact_text(sanitized)
    sanitized = _FORBIDDEN_TOKEN_RE.sub("***", sanitized)
    return sanitized


def _normalize_config_key(key_str: str) -> str:
    """将驼峰、短横线及混合配置键名统一归一化为小写下划线形式。"""
    stripped = key_str.strip()
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stripped)
    snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", snake)
    return snake.lower().replace("-", "_")


def _contains_non_unix_scheme(value: str) -> bool:
    """判断字符串是否包含除 unix:// 之外的任意协议前缀。"""
    return any(match.group(1).lower() != "unix" for match in _ANY_SCHEME_RE.finditer(value))


def _looks_like_remote_host(value: str) -> bool:
    """判断无协议头字符串是否为远程域名或主机端口地址。"""
    candidate = value.strip()
    if not candidate or candidate.startswith("/") or candidate.lower().startswith("unix://"):
        return False
    return bool(_REMOTE_HOST_VALUE_RE.fullmatch(candidate))


def _check_string_value(
    key_hint: str,
    value: str,
    *,
    allow_unix_scheme: bool = False,
) -> None:
    """检查单个字符串是否包含裸露凭据令牌、远程网络地址或非本机协议头，命中即脱敏拒收。"""
    safe_hint = redact_companion_text(key_hint)
    if _FORBIDDEN_TOKEN_RE.search(value):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            f"local-companion 配置字段 {safe_hint} 检测到禁止注入的敏感令牌格式，已拒绝加载",
            retryable=False,
        )
    if _contains_non_unix_scheme(value) or (
        not allow_unix_scheme and _ANY_SCHEME_RE.search(value)
    ):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"local-companion 配置字段 {safe_hint} 严禁使用远程或非本地套接字协议地址",
            retryable=False,
        )
    if _looks_like_remote_host(value):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            (
                f"local-companion 配置字段 {safe_hint} 检测到远程主机或域名地址，"
                "仅支持本机 Unix 域套接字"
            ),
            retryable=False,
        )


def _scan_value_recursive(key_hint: str, value: Any) -> None:
    """递归扫描任意嵌套配置值中的违禁凭据与非本机远程地址。"""
    if isinstance(value, str):
        if value.strip():
            _check_string_value(
                key_hint,
                value,
                allow_unix_scheme=(key_hint == "socket_path"),
            )
        return
    if isinstance(value, Path):
        text = str(value)
        if text.strip():
            _check_string_value(
                key_hint,
                text,
                allow_unix_scheme=(key_hint == "socket_path"),
            )
        return
    if isinstance(value, Mapping):
        _scan_mapping_recursive(value)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _scan_value_recursive(f"{key_hint}[{idx}]", item)


def _scan_mapping_recursive(mapping: Mapping[str, Any]) -> None:
    """递归扫描配置映射的键名（含驼峰与违禁字符串）及取值。"""
    for raw_key, val in mapping.items():
        key_str = str(raw_key)
        _check_string_value("配置键名", key_str, allow_unix_scheme=False)
        norm_key = _normalize_config_key(key_str)
        safe_key = redact_companion_text(key_str)

        if norm_key in _FORBIDDEN_CREDENTIAL_KEYS:
            if isinstance(val, str) and val.strip():
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    (
                        f"local-companion 守护桥禁止设置敏感凭据字段 ({safe_key})，"
                        "仅支持本机无密钥套接字桥接"
                    ),
                    retryable=False,
                )
            if val not in (None, "", False):
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    f"local-companion 守护桥禁止设置敏感凭据字段 ({safe_key})",
                    retryable=False,
                )

        if norm_key in _FORBIDDEN_REMOTE_ENDPOINT_KEYS:
            if isinstance(val, str) and val.strip():
                raise AdapterError(
                    AdapterErrorCode.PERMISSION_DENIED,
                    (
                        f"local-companion 守护桥禁止配置远程服务地址 ({safe_key})，"
                        "仅允许本机 Unix 域套接字"
                    ),
                    retryable=False,
                )
            if val not in (None, "", False):
                raise AdapterError(
                    AdapterErrorCode.PERMISSION_DENIED,
                    f"local-companion 守护桥禁止配置远程服务地址 ({safe_key})",
                    retryable=False,
                )

        _scan_value_recursive(key_str, val)


def _scan_config_violations(raw_config: Mapping[str, Any], env: Mapping[str, str]) -> None:
    """扫描配置与环境变量，主动拦截任何凭据注入或外网连接地址。"""
    for env_key in _FORBIDDEN_ENV_CREDENTIAL_VARS:
        env_val = str(env.get(env_key, "")).strip()
        if env_val:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "local-companion 守护桥禁止配置敏感凭据环境变量，仅支持通过本机 Unix 域套接字运行",
                retryable=False,
            )

    for env_key in _FORBIDDEN_ENV_REMOTE_VARS:
        env_val = str(env.get(env_key, "")).strip()
        if env_val:
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                "local-companion 守护桥禁止配置外部控制面或远程网络地址，仅支持本机 Unix 域套接字",
                retryable=False,
            )

    socket_env_val = env.get(ENV_SOCKET_PATH, "")
    if socket_env_val:
        _check_string_value("socket_path", socket_env_val, allow_unix_scheme=True)

    # 扫描所有插件前缀环境变量，防止通过未知扩展变量绕过合规守卫
    for env_key, env_raw in env.items():
        upper_key = str(env_key).strip().upper()
        if not upper_key.startswith(_ENV_PREFIX):
            continue
        env_text = str(env_raw or "").strip()
        if not env_text:
            continue
        suffix_norm = _normalize_config_key(upper_key[len(_ENV_PREFIX) :])
        if suffix_norm in _FORBIDDEN_CREDENTIAL_KEYS:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                f"local-companion 守护桥禁止设置敏感凭据环境变量 ({upper_key})",
                retryable=False,
            )
        if suffix_norm in _FORBIDDEN_REMOTE_ENDPOINT_KEYS:
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                f"local-companion 守护桥禁止配置远程地址环境变量 ({upper_key})",
                retryable=False,
            )
        _check_string_value(
            f"env[{upper_key}]",
            env_text,
            allow_unix_scheme=(upper_key == ENV_SOCKET_PATH),
        )

    _scan_mapping_recursive(raw_config)


def _normalize_socket_path(raw_path: str | Path) -> Path:
    """规范化本地 Unix 域套接字路径，仅放行本机绝对路径或 unix:/// 绝对路径。"""
    text = str(raw_path).strip()
    if not text:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "local-companion 本机套接字路径不能为空",
            retryable=False,
        )
    if "\x00" in text:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "local-companion 套接字路径包含非法空字节",
            retryable=False,
        )
    if _FORBIDDEN_TOKEN_RE.search(text):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "local-companion 套接字路径检测到违禁令牌格式，已拒绝",
            retryable=False,
        )
    if _contains_non_unix_scheme(text):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "local-companion 仅允许连接本机 Unix 域套接字，严禁使用非 unix:// 协议地址",
            retryable=False,
        )
    if text.lower().startswith("unix://"):
        stripped = text[7:]
        if not stripped or not stripped.startswith("/") or _ANY_SCHEME_RE.search(stripped):
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                "unix:// 套接字地址必须指向明确的本机绝对路径",
                retryable=False,
            )
        text = stripped

    if _looks_like_remote_host(text) or not text.startswith("/"):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "local-companion 套接字路径必须为本机绝对文件系统路径，严禁使用相对路径或远程地址",
            retryable=False,
        )

    candidate = Path(text)
    if ".." in candidate.parts:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "local-companion 套接字路径禁止包含路径穿越段",
            retryable=False,
        )
    return candidate


def _validate_positive_float(
    name: str,
    raw_value: Any,
    *,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"配置项 {name} 必须为数值类型",
            retryable=False,
        )
    val = float(raw_value)
    if not (minimum <= val <= maximum):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"配置项 {name} 超出允许范围 [{minimum}, {maximum}]",
            retryable=False,
        )
    return val


def _validate_max_line_bytes(raw_value: Any) -> int:
    if isinstance(raw_value, bool) or not isinstance(raw_value, int):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "配置项 max_line_bytes 必须为整数",
            retryable=False,
        )
    if not (MIN_LINE_BYTES_LIMIT <= raw_value <= MAX_LINE_BYTES_LIMIT):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            (
                f"配置项 max_line_bytes 必须在 "
                f"{MIN_LINE_BYTES_LIMIT}..{MAX_LINE_BYTES_LIMIT} 字节之间"
            ),
            retryable=False,
        )
    return raw_value


@dataclass(frozen=True)
class LocalCompanionConfig:
    """本地伴侣守护进程 Unix 域套接字适配器运行时配置。"""

    bot_id: str = DEFAULT_BOT_ID
    socket_path: Path = Path(DEFAULT_SOCKET_PATH)
    max_line_bytes: int = MAX_LINE_BYTES_LIMIT
    connect_timeout_s: float = 2.0
    request_timeout_s: float = 5.0
    write_timeout_s: float = 10.0
    heartbeat_interval_s: float | None = None
    reply_wait_s: float | None = None
    subscribe_session_id: str | None = None
    realtime_voice: bool = False

    @classmethod
    def from_mapping(
        cls,
        raw_config: Mapping[str, Any] | None = None,
        *,
        socket_path: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        bot_id: str = DEFAULT_BOT_ID,
    ) -> LocalCompanionConfig:
        """解析并执行零凭据、零网络地址及边界参数检查。"""
        active_env = os.environ if env is None else env
        cfg = dict(raw_config or {})

        if socket_path is not None:
            _check_string_value("socket_path", str(socket_path), allow_unix_scheme=True)

        # 第一道防线：扫描全部配置键值与环境变量中的违禁凭据及外网地址
        _scan_config_violations(cfg, active_env)

        # 套接字路径解析优先级：显式参数 > 配置项 socket_path > 环境变量 > 默认路径
        raw_socket = (
            socket_path
            if socket_path is not None and str(socket_path).strip()
            else cfg.get("socket_path")
            or active_env.get(ENV_SOCKET_PATH)
            or DEFAULT_SOCKET_PATH
        )
        resolved_socket = _normalize_socket_path(raw_socket)

        max_line_bytes = _validate_max_line_bytes(
            cfg.get("max_line_bytes", MAX_LINE_BYTES_LIMIT)
        )
        connect_timeout_s = _validate_positive_float(
            "connect_timeout_s",
            cfg.get("connect_timeout_s", 2.0),
            minimum=0.1,
            maximum=60.0,
        )
        request_timeout_s = _validate_positive_float(
            "request_timeout_s",
            cfg.get("request_timeout_s", 5.0),
            minimum=0.5,
            maximum=600.0,
        )
        write_timeout_s = _validate_positive_float(
            "write_timeout_s",
            cfg.get("write_timeout_s", 10.0),
            minimum=0.5,
            maximum=60.0,
        )

        hb_raw = cfg.get("heartbeat_interval_s")
        heartbeat_interval_s: float | None = None
        if hb_raw is not None:
            heartbeat_interval_s = _validate_positive_float(
                "heartbeat_interval_s",
                hb_raw,
                minimum=0.1,
                maximum=300.0,
            )

        reply_wait_raw = cfg.get("reply_wait_s")
        reply_wait_s: float | None = None
        if reply_wait_raw is not None:
            reply_wait_s = _validate_positive_float(
                "reply_wait_s",
                reply_wait_raw,
                minimum=1.0,
                maximum=600.0,
            )

        sub_sid_raw = cfg.get("subscribe_session_id")
        subscribe_session_id: str | None = None
        if sub_sid_raw is not None and str(sub_sid_raw).strip():
            subscribe_session_id = validate_session_id(str(sub_sid_raw))

        realtime_voice = bool(cfg.get("realtime_voice", False))
        if realtime_voice:
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                "local-companion 伴侣插件当前版本不支持开启实时语音能力",
                retryable=False,
            )

        return cls(
            bot_id=bot_id,
            socket_path=resolved_socket,
            max_line_bytes=max_line_bytes,
            connect_timeout_s=connect_timeout_s,
            request_timeout_s=request_timeout_s,
            write_timeout_s=write_timeout_s,
            heartbeat_interval_s=heartbeat_interval_s,
            reply_wait_s=reply_wait_s,
            subscribe_session_id=subscribe_session_id,
            realtime_voice=False,
        )


def validate_session_id(session_id: str) -> str:
    """严格校验 session_id 必须匹配 ^[A-Za-z0-9-]{1,64}$，拦截路径穿越字符。"""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "session_id 格式非法，仅允许 1 至 64 位字母、数字与短横线",
            retryable=False,
        )
    return session_id


def _decode_data_uri(ref_uri: str, expected_mime: str) -> bytes:
    """解析并严格验证 data:<mime>;base64,... 内联图片载荷。"""
    match = _DATA_URI_RE.fullmatch(ref_uri.strip())
    if not match:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片 ref_uri 必须为合法的 Base64 data URI 格式",
            retryable=False,
        )
    uri_mime = match.group("mime").lower()
    if uri_mime not in ALLOWED_IMAGE_MIMES:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"不支持的图片 MIME 类型: {uri_mime}",
            retryable=False,
        )
    if uri_mime != expected_mime:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"图片 data URI 类型 ({uri_mime}) 与声明类型 ({expected_mime}) 不一致",
            retryable=False,
        )
    b64_payload = "".join(match.group("data").split())
    try:
        raw_bytes = base64.b64decode(b64_payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片 Base64 数据损坏或编码格式非法",
            retryable=False,
            cause=exc,
        ) from exc
    if not raw_bytes:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片解码后字节内容为空",
            retryable=False,
        )
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"图片解码大小 ({len(raw_bytes)} 字节) 超过 2 MiB 上限",
            retryable=False,
        )
    return raw_bytes


async def extract_and_validate_image(
    turn_ctx: TurnContext,
    *,
    media_resolver: MediaBytesResolver | None = None,
) -> dict[str, str] | None:
    """提取并校验随行图片附件（MIME 白名单、Base64 校验与 2 MiB 上限）。"""
    items = turn_ctx.media_items or []
    if not items:
        return None
    if len(items) > 1:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "local-companion 单行协议单次仅支持附加 1 张图片",
            retryable=False,
        )

    item = items[0]
    if item.kind != MediaKind.IMAGE:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"local-companion 本地消息接口不支持附件类型: {item.kind}",
            retryable=False,
        )

    mime = item.mime_type.strip().lower()
    if mime not in ALLOWED_IMAGE_MIMES:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"不支持的图片 MIME 类型: {mime}",
            retryable=False,
        )

    if isinstance(item.byte_length, bool) or not isinstance(item.byte_length, int):
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片声明字节长度必须为整数",
            retryable=False,
        )
    if item.byte_length <= 0:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片声明字节长度必须大于 0（禁止声明 0 字节却携带非空载荷）",
            retryable=False,
        )
    if item.byte_length > MAX_IMAGE_BYTES:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"图片字节大小 ({item.byte_length} 字节) 超过 2 MiB 上限",
            retryable=False,
        )

    raw_bytes: bytes | None = None
    if item.ref_uri and item.ref_uri.strip().lower().startswith("data:"):
        raw_bytes = _decode_data_uri(item.ref_uri, mime)
    elif media_resolver is not None:
        resolved = media_resolver(item)
        if inspect.isawaitable(resolved):
            resolved = await resolved
        if not isinstance(resolved, (bytes, bytearray)):
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "媒体字节解析器返回了非字节数据",
                retryable=False,
            )
        raw_bytes = bytes(resolved)
    else:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "缺少可信图片字节来源（需提供 data URI 或受控媒体解析器）",
            retryable=False,
        )

    if not raw_bytes:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片内容不能为空字节",
            retryable=False,
        )
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"图片字节大小 ({len(raw_bytes)} 字节) 超过 2 MiB 上限",
            retryable=False,
        )
    if len(raw_bytes) != item.byte_length:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片实际字节长度与声明长度不一致",
            retryable=False,
        )
    actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha256 != item.sha256:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片 SHA-256 摘要校验不匹配",
            retryable=False,
        )

    encoded_b64 = base64.b64encode(raw_bytes).decode("ascii")
    return {
        "mime_type": mime,
        "data_base64": encoded_b64,
        "filename": _MIME_DEFAULT_FILENAME.get(mime, "image.bin"),
    }


async def build_message_payload(
    turn_ctx: TurnContext,
    *,
    config: LocalCompanionConfig,
    media_resolver: MediaBytesResolver | None = None,
) -> tuple[dict[str, Any], bytes]:
    """完成全部本地前瞻拦截并序列化为单行换行分隔 JSON 字节帧。"""
    session_id = validate_session_id(turn_ctx.session_id)
    if not isinstance(turn_ctx.node_id, str) or not turn_ctx.node_id.strip():
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "节点标识 node_id 必须为非空字符串",
            retryable=False,
        )

    if getattr(turn_ctx, "audio_ref", None) is not None:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "local-companion 本机单行套接字接口不支持携带 audio_ref 音频附件",
            retryable=False,
        )

    raw_text = turn_ctx.text
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "消息文本必须为非空且非纯空白字符串",
            retryable=False,
        )

    image_obj = await extract_and_validate_image(turn_ctx, media_resolver=media_resolver)

    payload: dict[str, Any] = {
        "message": raw_text,
        "session_id": session_id,
    }
    if image_obj is not None:
        payload["image"] = image_obj
    if config.reply_wait_s is not None:
        payload["wait"] = config.reply_wait_s

    encoded_line = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")

    if len(encoded_line) > config.max_line_bytes:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            (
                f"请求序列化单行大小 ({len(encoded_line)} 字节) "
                f"超过允许上限 ({config.max_line_bytes} 字节)"
            ),
            retryable=False,
        )

    return payload, encoded_line
