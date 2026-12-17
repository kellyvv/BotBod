"""Skydive for Mac 适配器配置解析、零凭据与零外网合规守卫。"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ._sdk_compat import (
    BOT_ID_PATTERN,
    DEFAULT_SENSITIVE_KEYS,
    AdapterError,
    AdapterErrorCode,
    redact_text,
)

DEFAULT_BOT_ID = "skydive-mac"
ENV_PREFIX = "BOTBOD_SKYDIVE_MAC_"
MAX_LINE_BYTES = 4 * 1024 * 1024

DEFAULT_HOST_BUNDLE_ID = "com.openai.codex"
DEFAULT_SKYDIVE_BUNDLE_ID = "com.openai.sky.dive"
DEFAULT_TEAM_IDENTIFIER = "2DC432GLL2"

TransportMode = Literal["stdio", "unix_socket", "reverse_ws"]
ReplyMode = Literal["shortcut", "panel"]

EDGE_TOKEN_MIN_LENGTH = 32
EDGE_TOKEN_MAX_LENGTH = 256

_VALID_TRANSPORT_MODES: frozenset[str] = frozenset({"stdio", "unix_socket", "reverse_ws"})
_VALID_REPLY_MODES: frozenset[str] = frozenset({"shortcut", "panel"})

_BOT_ID_RE = re.compile(BOT_ID_PATTERN)
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_TEAM_ID_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")

# 匹配任意协议头，用于严格拦截除 unix:// 之外的所有远程协议
_ANY_SCHEME_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*)://")
_REMOTE_URL_RE = re.compile(
    r"(?i)(?:https?|wss?|ftp|ftps|tls|tcp|udp|grpc|grpcs|file)://[^\s<>\"']+"
)
_REMOTE_HOST_RE = re.compile(
    r"(?i)^(?:"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?::\d{1,5})?(?:/[^\s]*)?"
    r"|(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?:/[^\s]*)?"
    r"|localhost:\d{1,5}(?:/[^\s]*)?"
    r")$"
)
_FORBIDDEN_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:"
    r"(?:pat|tok|sec|whsec)_[A-Za-z0-9_-]{4,}"
    r"|sk[-_][A-Za-z0-9_-]{12,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|gh[pousr]_[A-Za-z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|(?:bbdt|bbrt|bbsdk|bboc|bb_ocs)_[A-Za-z0-9_-]{12,}"
    r"|(?:xox[bpar]|xapp)-[A-Za-z0-9-]{6,}"
    r"|(?:bearer|basic)\s+[A-Za-z0-9._~+/=:-]{6,}"
    r")"
)

_SUBPROCESS_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "__CF_USER_TEXT_ENCODING",
    "SHELL",
)


def build_minimal_subprocess_env(
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构建启动原生桥接核子进程所需的最小环境变量白名单，防止泄露中枢密钥与令牌。"""
    src = os.environ if source_env is None else source_env
    return {k: str(src[k]) for k in _SUBPROCESS_ENV_ALLOWLIST if k in src and src[k] is not None}


_FORBIDDEN_CREDENTIAL_KEYS: frozenset[str] = DEFAULT_SENSITIVE_KEYS | frozenset(
    {
        "auth_token",
        "bearer_token",
        "client_token",
        "session_token",
        "sdk_token",
        "oauth_token",
        "oauthtoken",
        "o_auth_token",
        "secret_key",
        "credential",
        "credentials",
        "passphrase",
        "api_secret",
        "apisecret",
        "access_key",
        "accesskey",
        "session_key",
    }
)

_FORBIDDEN_REMOTE_KEYS: frozenset[str] = frozenset(
    {
        "api_url",
        "api_base",
        "api_base_url",
        "base_url",
        "server_url",
        "remote_url",
        "remote_host",
        "server_host",
        "endpoint",
        "endpoint_url",
        "ws_url",
        "wss_url",
        "http_url",
        "https_url",
        "tcp_url",
        "proxy_url",
        "http_proxy",
        "https_proxy",
        "webhook_url",
        "cloud_url",
    }
)

_ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "transport_mode",
        "edge_token",
        "host_binary_path",
        "socket_path",
        "reply_mode",
        "keep_open",
        "launch_if_needed",
        "restore_host_focus",
        "require_approval_for_write",
        "approval_timeout_s",
        "task_timeout_s",
        "request_timeout_s",
        "host_bundle_id",
        "skydive_bundle_id",
        "team_identifier",
        "allow_unverified_host",
    }
)

_BUNDLE_ID_KEYS: frozenset[str] = frozenset({"host_bundle_id", "skydive_bundle_id"})
_TRUE_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS: frozenset[str] = frozenset({"0", "false", "no", "off"})


def default_host_binary_path() -> Path:
    """返回本插件目录下默认的 macOS 原生桥接核可执行文件路径。"""
    plugin_root = Path(__file__).resolve().parents[2]
    return plugin_root / "native" / "macos" / "build" / "botbod-skydive-host"


def redact_skydive_text(text: str) -> str:
    """对外部地址、常见令牌前缀与敏感键值对执行强制脱敏。"""
    if not text:
        return text
    sanitized = _REMOTE_URL_RE.sub("***", text)
    sanitized = redact_text(sanitized)
    sanitized = _FORBIDDEN_TOKEN_RE.sub("***", sanitized)
    return sanitized


def _normalize_key(raw_key: str) -> str:
    """将驼峰或短横线键名统一转换为小写下划线形式。"""
    stripped = raw_key.strip()
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stripped)
    snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", snake)
    return snake.lower().replace("-", "_")


def _is_forbidden_credential_key(norm_key: str) -> bool:
    if norm_key in _FORBIDDEN_CREDENTIAL_KEYS:
        return True
    parts = set(norm_key.split("_"))
    return bool(parts & {"password", "passwd", "passphrase", "secret", "token", "apikey"})


def _contains_non_unix_scheme(value: str) -> bool:
    return any(match.group(1).lower() != "unix" for match in _ANY_SCHEME_RE.finditer(value))


def _check_no_control_chars(name: str, value: str) -> None:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"skydive-mac 配置项 {name} 禁止包含换行符或空字节",
            retryable=False,
        )


def _check_string_safety(
    key_hint: str,
    norm_key: str,
    value: str,
    *,
    allow_unix_scheme: bool = False,
) -> None:
    safe_hint = redact_skydive_text(key_hint)
    if _FORBIDDEN_TOKEN_RE.search(value):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            f"skydive-mac 配置项 {safe_hint} 检测到禁止注入的敏感令牌格式，已拒绝加载",
            retryable=False,
        )
    if _contains_non_unix_scheme(value) or (not allow_unix_scheme and _ANY_SCHEME_RE.search(value)):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"skydive-mac 配置项 {safe_hint} 仅支持本机通信，严禁配置远程网络协议地址",
            retryable=False,
        )
    if norm_key in _BUNDLE_ID_KEYS:
        return
    candidate = value.strip()
    if (
        candidate
        and not candidate.startswith("/")
        and not candidate.lower().startswith("unix://")
        and _REMOTE_HOST_RE.fullmatch(candidate)
    ):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"skydive-mac 配置项 {safe_hint} 检测到远程主机或域名地址，已拒绝加载",
            retryable=False,
        )


def _scan_value_recursive(key_hint: str, norm_key: str, value: Any) -> None:
    if isinstance(value, str):
        if value.strip():
            _check_string_safety(
                key_hint,
                norm_key,
                value,
                allow_unix_scheme=(norm_key == "socket_path"),
            )
        return
    if isinstance(value, Path):
        text = str(value)
        if text.strip():
            _check_string_safety(
                key_hint,
                norm_key,
                text,
                allow_unix_scheme=(norm_key == "socket_path"),
            )
        return
    if isinstance(value, Mapping):
        _scan_mapping_recursive(value)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _scan_value_recursive(f"{key_hint}[{idx}]", norm_key, item)


def _scan_mapping_recursive(
    mapping: Mapping[str, Any],
    *,
    allow_edge_token: bool = False,
) -> None:
    for raw_key, val in mapping.items():
        key_str = str(raw_key)
        norm_key = _normalize_key(key_str)
        safe_key = redact_skydive_text(key_str)
        _check_string_safety("配置键名", "key", key_str, allow_unix_scheme=False)

        if allow_edge_token and key_str == "edge_token":
            # reverse_ws 模式下放行顶层 edge_token，交由专用校验器核验长度与字符集，不回显原文
            continue

        if _is_forbidden_credential_key(norm_key):
            if norm_key == "edge_token":
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "skydive-mac 在 stdio / unix_socket 模式下严格零凭据运行，禁止配置 edge_token",
                    retryable=False,
                )
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                f"skydive-mac 禁止配置敏感凭据字段 {safe_key}，本插件严格零凭据运行",
                retryable=False,
            )
        if norm_key in _FORBIDDEN_REMOTE_KEYS:
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                f"skydive-mac 禁止配置远程地址字段 {safe_key}，本插件不主动外连远程地址",
                retryable=False,
            )
        _scan_value_recursive(key_str, norm_key, val)


def _scan_env_violations(
    env: Mapping[str, str],
    *,
    allow_edge_token: bool = False,
) -> None:
    for raw_key, raw_val in env.items():
        upper_key = str(raw_key).strip().upper()
        if not upper_key.startswith(ENV_PREFIX):
            continue
        suffix = upper_key[len(ENV_PREFIX) :]
        if not suffix:
            continue
        norm_suffix = _normalize_key(suffix)
        text = "" if raw_val is None else str(raw_val)
        if not text.strip():
            continue
        if allow_edge_token and norm_suffix == "edge_token":
            continue
        if _is_forbidden_credential_key(norm_suffix):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                f"skydive-mac 禁止配置敏感凭据环境变量 {upper_key}",
                retryable=False,
            )
        if norm_suffix in _FORBIDDEN_REMOTE_KEYS:
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                f"skydive-mac 禁止配置远程地址环境变量 {upper_key}",
                retryable=False,
            )
        _check_string_safety(
            upper_key,
            norm_suffix,
            text,
            allow_unix_scheme=(norm_suffix == "socket_path"),
        )


def _validate_edge_token(raw_value: Any) -> str:
    """校验 reverse_ws 模式的边缘反向长连令牌，所有异常均严格脱敏不回显原文。"""
    if raw_value is None:
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            (
                "skydive-mac 在 reverse_ws 模式下必须提供 edge_token"
                f"（长度 {EDGE_TOKEN_MIN_LENGTH}～{EDGE_TOKEN_MAX_LENGTH} 个非空白字符）"
            ),
            retryable=False,
        )
    if not isinstance(raw_value, str):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "skydive-mac 配置项 edge_token 必须为字符串",
            retryable=False,
        )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_value):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "skydive-mac 配置项 edge_token 禁止包含空白或控制字符",
            retryable=False,
        )
    if _ANY_SCHEME_RE.search(raw_value):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "skydive-mac 配置项 edge_token 禁止包含网络协议地址格式",
            retryable=False,
        )
    if not (EDGE_TOKEN_MIN_LENGTH <= len(raw_value) <= EDGE_TOKEN_MAX_LENGTH):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            (
                "skydive-mac 配置项 edge_token 长度必须位于 "
                f"{EDGE_TOKEN_MIN_LENGTH}～{EDGE_TOKEN_MAX_LENGTH} 个字符之间"
            ),
            retryable=False,
        )
    return raw_value


def normalize_socket_path(raw_path: str | Path) -> Path:
    """规范化本机 Unix 域套接字路径，仅放行绝对路径或 unix:/// 前缀的绝对路径。"""
    text = str(raw_path)
    _check_no_control_chars("socket_path", text)
    stripped_outer = text.strip()
    if not stripped_outer:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 socket_path 不能为空",
            retryable=False,
        )
    if _FORBIDDEN_TOKEN_RE.search(stripped_outer):
        raise AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            "skydive-mac 的 socket_path 检测到违禁令牌格式",
            retryable=False,
        )
    if _contains_non_unix_scheme(stripped_outer):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 socket_path 严禁使用非 unix:// 协议地址",
            retryable=False,
        )
    if stripped_outer.lower().startswith("unix://"):
        if not stripped_outer.lower().startswith("unix:///"):
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                "unix:// 套接字地址必须以 unix:/// 开头并指向本机绝对路径",
                retryable=False,
            )
        stripped_outer = stripped_outer[7:]
        if _ANY_SCHEME_RE.search(stripped_outer):
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                "skydive-mac 的 socket_path 不允许嵌套协议前缀",
                retryable=False,
            )
    if not stripped_outer.startswith("/") or _REMOTE_HOST_RE.fullmatch(stripped_outer):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 socket_path 必须为本机绝对路径或 unix:/// 绝对路径",
            retryable=False,
        )
    candidate = Path(stripped_outer)
    if ".." in candidate.parts:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 socket_path 禁止包含路径穿越段",
            retryable=False,
        )
    return candidate


def _normalize_binary_path(raw_path: str | Path) -> Path:
    text = str(raw_path)
    _check_no_control_chars("host_binary_path", text)
    stripped = text.strip()
    if not stripped:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "skydive-mac 的 host_binary_path 不能为空白字符串",
            retryable=False,
        )
    if _ANY_SCHEME_RE.search(stripped):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 host_binary_path 仅接受本机文件系统绝对路径",
            retryable=False,
        )
    if not stripped.startswith("/"):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 host_binary_path 必须为本机绝对路径",
            retryable=False,
        )
    candidate = Path(stripped)
    if ".." in candidate.parts:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "skydive-mac 的 host_binary_path 禁止包含路径穿越段",
            retryable=False,
        )
    return candidate


def _parse_bool(name: str, raw_value: Any) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, str):
        lowered = raw_value.strip().lower()
        if lowered in _TRUE_STRINGS:
            return True
        if lowered in _FALSE_STRINGS:
            return False
    raise AdapterError(
        AdapterErrorCode.PROTOCOL_ERROR,
        f"skydive-mac 配置项 {name} 必须为布尔值",
        retryable=False,
    )


def _parse_number(name: str, raw_value: Any, *, minimum: float, maximum: float) -> float:
    if isinstance(raw_value, bool):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"skydive-mac 配置项 {name} 不接受布尔值",
            retryable=False,
        )
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        try:
            val = float(text)
        except ValueError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"skydive-mac 配置项 {name} 必须为有效数值",
                retryable=False,
                cause=exc,
            ) from exc
    else:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"skydive-mac 配置项 {name} 必须为数值类型",
            retryable=False,
        )
    if not math.isfinite(val) or not (minimum <= val <= maximum):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"skydive-mac 配置项 {name} 超出允许范围 [{minimum:g}, {maximum:g}]",
            retryable=False,
        )
    return val


def _parse_bundle_id(name: str, raw_value: Any) -> str:
    if not isinstance(raw_value, str):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"skydive-mac 配置项 {name} 必须为字符串",
            retryable=False,
        )
    _check_no_control_chars(name, raw_value)
    cleaned = raw_value.strip()
    if not _BUNDLE_ID_RE.fullmatch(cleaned):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"skydive-mac 配置项 {name} 不是合法的 macOS 包标识符",
            retryable=False,
        )
    return cleaned


def _parse_team_identifier(raw_value: Any) -> str:
    if not isinstance(raw_value, str):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "skydive-mac 配置项 team_identifier 必须为字符串",
            retryable=False,
        )
    _check_no_control_chars("team_identifier", raw_value)
    cleaned = raw_value.strip()
    if not _TEAM_ID_RE.fullmatch(cleaned):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "skydive-mac 配置项 team_identifier 格式非法",
            retryable=False,
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class SkydiveMacConfig:
    """Skydive for Mac 适配器运行时配置。"""

    bot_id: str = DEFAULT_BOT_ID
    transport_mode: TransportMode = "stdio"
    edge_token: str | None = field(default=None, repr=False)
    host_binary_path: Path | None = None
    socket_path: Path | None = None
    reply_mode: ReplyMode = "shortcut"
    keep_open: bool = True
    launch_if_needed: bool = True
    restore_host_focus: bool = True
    require_approval_for_write: bool = True
    approval_timeout_s: float = 90.0
    task_timeout_s: float = 90.0
    request_timeout_s: float = 20.0
    host_bundle_id: str = DEFAULT_HOST_BUNDLE_ID
    skydive_bundle_id: str = DEFAULT_SKYDIVE_BUNDLE_ID
    team_identifier: str = DEFAULT_TEAM_IDENTIFIER
    allow_unverified_host: bool = False

    def resolve_host_binary_path(self) -> Path:
        """返回生效的原生桥接核可执行文件路径。"""
        if self.host_binary_path is not None:
            return self.host_binary_path
        return default_host_binary_path()

    def base_host_params(self) -> dict[str, Any]:
        """构造传递给原生桥接核的公共参数；reverse_ws 下严禁从远端下发签名校验覆盖字段。"""
        if self.transport_mode == "reverse_ws":
            return {}
        return {
            "host_bundle_id": self.host_bundle_id,
            "skydive_bundle_id": self.skydive_bundle_id,
            "team_identifier": self.team_identifier,
            "allow_unverified_host": self.allow_unverified_host,
        }

    def to_mapping(self, *, include_edge_token: bool = False) -> dict[str, Any]:
        """导出可序列化配置字典；默认省略 edge_token 以防日志或状态快照泄露。"""
        data: dict[str, Any] = {
            "transport_mode": self.transport_mode,
            "host_binary_path": str(self.host_binary_path) if self.host_binary_path else None,
            "socket_path": str(self.socket_path) if self.socket_path else None,
            "reply_mode": self.reply_mode,
            "keep_open": self.keep_open,
            "launch_if_needed": self.launch_if_needed,
            "restore_host_focus": self.restore_host_focus,
            "require_approval_for_write": self.require_approval_for_write,
            "approval_timeout_s": self.approval_timeout_s,
            "task_timeout_s": self.task_timeout_s,
            "request_timeout_s": self.request_timeout_s,
            "host_bundle_id": self.host_bundle_id,
            "skydive_bundle_id": self.skydive_bundle_id,
            "team_identifier": self.team_identifier,
            "allow_unverified_host": self.allow_unverified_host,
        }
        if include_edge_token and self.edge_token is not None:
            data["edge_token"] = self.edge_token
        return data

    @classmethod
    def from_mapping(
        cls,
        raw_config: Mapping[str, Any] | None = None,
        *,
        bot_id: str = DEFAULT_BOT_ID,
        env: Mapping[str, str] | None = None,
    ) -> SkydiveMacConfig:
        """从配置映射与 `BOTBOD_SKYDIVE_MAC_*` 环境变量解析并校验配置。"""
        effective_env: Mapping[str, str] = os.environ if env is None else env
        mapping: dict[str, Any] = dict(raw_config) if isinstance(raw_config, Mapping) else {}

        raw_mode_hint = mapping.get("transport_mode")
        if raw_mode_hint is None:
            raw_mode_hint = effective_env.get(f"{ENV_PREFIX}TRANSPORT_MODE")
        allow_edge_token = (
            isinstance(raw_mode_hint, str) and raw_mode_hint.strip().lower() == "reverse_ws"
        )

        _scan_env_violations(effective_env, allow_edge_token=allow_edge_token)
        _scan_mapping_recursive(mapping, allow_edge_token=allow_edge_token)

        if not isinstance(bot_id, str) or not _BOT_ID_RE.fullmatch(bot_id):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 配置项 bot_id 格式非法",
                retryable=False,
            )

        unknown_keys = sorted(str(k) for k in mapping if str(k) not in _ALLOWED_CONFIG_KEYS)
        if unknown_keys:
            joined = ", ".join(redact_skydive_text(k) for k in unknown_keys[:8])
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"skydive-mac 包含未声明的配置字段: {joined}",
                retryable=False,
            )

        def pick(key: str, default: Any) -> Any:
            if key in mapping and mapping[key] is not None:
                return mapping[key]
            env_name = f"{ENV_PREFIX}{key.upper()}"
            if env_name in effective_env:
                raw_env = effective_env[env_name]
                if raw_env is not None and str(raw_env) != "":
                    return str(raw_env)
            return default

        raw_mode = pick("transport_mode", "stdio")
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in _VALID_TRANSPORT_MODES:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 配置项 transport_mode 仅支持 stdio、unix_socket 或 reverse_ws",
                retryable=False,
            )
        mode_lower = raw_mode.strip().lower()
        transport_mode: TransportMode
        if mode_lower == "unix_socket":
            transport_mode = "unix_socket"
        elif mode_lower == "reverse_ws":
            transport_mode = "reverse_ws"
        else:
            transport_mode = "stdio"

        edge_token: str | None = None
        if transport_mode == "reverse_ws":
            if "edge_token" in mapping:
                raw_edge_token: Any = mapping["edge_token"]
                if raw_edge_token is None:
                    env_token = effective_env.get(f"{ENV_PREFIX}EDGE_TOKEN")
                    raw_edge_token = str(env_token) if env_token is not None else None
            else:
                env_token = effective_env.get(f"{ENV_PREFIX}EDGE_TOKEN")
                raw_edge_token = str(env_token) if env_token is not None else None
            edge_token = _validate_edge_token(raw_edge_token)

        raw_bin = pick("host_binary_path", None)
        host_binary_path: Path | None
        if raw_bin is None or (isinstance(raw_bin, str) and raw_bin == ""):
            host_binary_path = None
        elif isinstance(raw_bin, (str, Path)):
            host_binary_path = _normalize_binary_path(raw_bin)
        else:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 配置项 host_binary_path 必须为路径字符串",
                retryable=False,
            )

        raw_sock = pick("socket_path", None)
        socket_path: Path | None
        if raw_sock is None or (isinstance(raw_sock, str) and raw_sock == ""):
            socket_path = None
        elif isinstance(raw_sock, (str, Path)):
            socket_path = normalize_socket_path(raw_sock)
        else:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 配置项 socket_path 必须为路径字符串",
                retryable=False,
            )

        if transport_mode == "unix_socket" and socket_path is None:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 在 unix_socket 模式下必须提供 socket_path 绝对路径",
                retryable=False,
            )

        raw_reply = pick("reply_mode", "shortcut")
        if not isinstance(raw_reply, str) or raw_reply.strip().lower() not in _VALID_REPLY_MODES:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "skydive-mac 配置项 reply_mode 仅支持 shortcut 或 panel",
                retryable=False,
            )
        reply_mode: ReplyMode = "panel" if raw_reply.strip().lower() == "panel" else "shortcut"

        return cls(
            bot_id=bot_id,
            transport_mode=transport_mode,
            edge_token=edge_token,
            host_binary_path=host_binary_path,
            socket_path=socket_path,
            reply_mode=reply_mode,
            keep_open=_parse_bool("keep_open", pick("keep_open", True)),
            launch_if_needed=_parse_bool("launch_if_needed", pick("launch_if_needed", True)),
            restore_host_focus=_parse_bool("restore_host_focus", pick("restore_host_focus", True)),
            require_approval_for_write=_parse_bool(
                "require_approval_for_write",
                pick("require_approval_for_write", True),
            ),
            approval_timeout_s=_parse_number(
                "approval_timeout_s",
                pick("approval_timeout_s", 90.0),
                minimum=10.0,
                maximum=300.0,
            ),
            task_timeout_s=_parse_number(
                "task_timeout_s",
                pick("task_timeout_s", 90.0),
                minimum=10.0,
                maximum=300.0,
            ),
            request_timeout_s=_parse_number(
                "request_timeout_s",
                pick("request_timeout_s", 20.0),
                minimum=2.0,
                maximum=60.0,
            ),
            host_bundle_id=_parse_bundle_id(
                "host_bundle_id",
                pick("host_bundle_id", DEFAULT_HOST_BUNDLE_ID),
            ),
            skydive_bundle_id=_parse_bundle_id(
                "skydive_bundle_id",
                pick("skydive_bundle_id", DEFAULT_SKYDIVE_BUNDLE_ID),
            ),
            team_identifier=_parse_team_identifier(
                pick("team_identifier", DEFAULT_TEAM_IDENTIFIER)
            ),
            allow_unverified_host=_parse_bool(
                "allow_unverified_host",
                pick("allow_unverified_host", False),
            ),
        )
