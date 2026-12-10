"""扣子（Coze）适配器多源配置解析、WebSocket 地址推导与密钥脱敏模型。"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from ._sdk_compat import BOT_ID_PATTERN, AdapterError, AdapterErrorCode, mask_secret
from .errors import sanitize_coze_text

DEFAULT_COZE_API_BASE = "https://api.coze.cn"
DEFAULT_COZE_WS_PATH = "/v1/realtime"
DEFAULT_COZE_CHAT_PATH = "/v3/chat"
DEFAULT_COZE_SUBMIT_TOOL_PATH = "/v3/chat/submit_tool_outputs"

_BOT_ID_RE = re.compile(BOT_ID_PATTERN)


def derive_ws_base(api_base: str, *, secrets: Sequence[str] = ()) -> str:
    """从 HTTP 基础地址自动推导 WebSocket 基础地址（http->ws，https->wss）。"""
    cleaned = api_base.strip().rstrip("/")
    if not cleaned:
        return "wss://ws.coze.cn"
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in {"ws", "wss"}:
        ws_scheme = scheme
    else:
        safe_scheme = sanitize_coze_text(parsed.scheme or "empty", secrets=secrets)
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"不支持的 Coze 地址协议头: {safe_scheme}",
        )
    return urlunsplit((ws_scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")).rstrip("/")


def is_loopback_url(raw_url: str) -> bool:
    """判断 URL 主机是否为本地回环地址，以便绕过环境 HTTP 代理直连本地端点。"""
    if not raw_url:
        return False
    parsed = urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


def normalize_http_base(raw_url: str, *, secrets: Sequence[str] = ()) -> str:
    """规范化 HTTP 基础地址并校验协议头。"""
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"非法的 Coze HTTP 基础地址: {sanitize_coze_text(raw_url, secrets=secrets)}",
        )
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc, parsed.path.rstrip("/"), "", "")
    ).rstrip("/")


def normalize_ws_base(raw_url: str, *, secrets: Sequence[str] = ()) -> str:
    """规范化 WebSocket 基础地址并校验协议头。"""
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        return derive_ws_base(cleaned, secrets=secrets)
    if scheme not in {"ws", "wss"} or not parsed.netloc:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"非法的 Coze WebSocket 基础地址: {sanitize_coze_text(raw_url, secrets=secrets)}",
        )
    return urlunsplit((scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")).rstrip("/")


class CozeConfig(BaseModel):
    """字节扣子适配器配置模型，兼容多套字段别名与环境变量回退。"""

    model_config = ConfigDict(extra="allow")

    bot_id: str = Field(default="coze", pattern=BOT_ID_PATTERN)
    coze_bot_id: str | None = None
    api_base: str = DEFAULT_COZE_API_BASE
    ws_base: str = "wss://api.coze.cn"
    ws_path: str = DEFAULT_COZE_WS_PATH
    chat_path: str = DEFAULT_COZE_CHAT_PATH
    submit_tool_outputs_path: str = DEFAULT_COZE_SUBMIT_TOOL_PATH
    health_path: str | None = None
    access_token: str = ""
    refresh_token: str = ""
    user_id: str = "botbod-user"
    echo_session: bool = False
    request_timeout_s: float = Field(default=30.0, ge=0.5, le=300.0)
    connect_timeout_s: float = Field(default=10.0, ge=0.5, le=60.0)
    tool_wait_timeout_s: float = Field(default=30.0, ge=0.5, le=300.0)
    max_tool_rounds: int = Field(default=5, ge=1, le=16)
    max_sse_event_bytes: int = Field(default=1024 * 1024, ge=4096, le=16 * 1024 * 1024)
    voice_uplink_mode: Literal["binary", "json_base64"] = "binary"
    trust_env: bool | None = None

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any] | CozeConfig | None = None,
        *,
        env: Mapping[str, str] | None = None,
        **overrides: Any,
    ) -> CozeConfig:
        """从字典、已有配置、环境变量与关键字覆写合并构造 CozeConfig。"""
        if isinstance(raw, CozeConfig) and not overrides:
            return raw

        env_map = env if env is not None else os.environ
        if isinstance(raw, CozeConfig):
            merged: dict[str, Any] = raw.model_dump()
            if (
                overrides.get("api_base_url")
                or overrides.get("api_base")
                or overrides.get("endpoint")
            ) and not (
                overrides.get("ws_base_url")
                or overrides.get("ws_base")
                or overrides.get("ws_url")
            ):
                merged.pop("ws_base", None)
        else:
            merged = dict(raw or {})
        merged.update({k: v for k, v in overrides.items() if v is not None})

        # 提前提取并收集所有已知凭据，确保后续 URL 校验与参数校验报错全程零泄密
        raw_token = merged.get("access_token")
        if raw_token is None:
            raw_token = env_map.get("BOTBOD_COZE_ACCESS_TOKEN", "")
        access_token = str(raw_token).strip()

        raw_refresh = merged.get("refresh_token")
        if raw_refresh is None:
            raw_refresh = env_map.get("BOTBOD_COZE_REFRESH_TOKEN", "")
        refresh_token = str(raw_refresh).strip()

        known_secrets = tuple(item for item in (access_token, refresh_token) if item)

        explicit_http = (
            merged.pop("api_base_url", None)
            or merged.get("api_base")
            or merged.pop("endpoint", None)
        )
        raw_api = explicit_http or env_map.get("BOTBOD_COZE_API_BASE") or DEFAULT_COZE_API_BASE
        api_base = normalize_http_base(str(raw_api), secrets=known_secrets)

        explicit_ws = (
            merged.pop("ws_base_url", None)
            or merged.get("ws_base")
            or merged.pop("ws_url", None)
        )
        if explicit_ws:
            ws_base = normalize_ws_base(str(explicit_ws), secrets=known_secrets)
        elif explicit_http:
            # 显式传入 HTTP 地址而未显式指定 WS 地址时，优先自动推导，避免被全局环境变量劫持
            ws_base = derive_ws_base(api_base, secrets=known_secrets)
        else:
            env_ws = env_map.get("BOTBOD_COZE_WS_URL")
            ws_base = (
                normalize_ws_base(str(env_ws), secrets=known_secrets)
                if env_ws
                else derive_ws_base(api_base, secrets=known_secrets)
            )

        # 兼容外部仅传 bot_id 指向扣子平台数字 ID 或传标准 ABI bot_id 的情况
        raw_bot_id = merged.get("bot_id")
        raw_coze_bot_id = merged.get("coze_bot_id") or env_map.get("BOTBOD_COZE_BOT_ID")
        abi_bot_id = "coze"
        if isinstance(raw_bot_id, str) and raw_bot_id.strip():
            cand = raw_bot_id.strip()
            if not cand.isdigit() and _BOT_ID_RE.match(cand):
                abi_bot_id = cand
            elif not raw_coze_bot_id:
                raw_coze_bot_id = cand
        if raw_coze_bot_id is None and abi_bot_id != "coze":
            raw_coze_bot_id = abi_bot_id

        ws_path = str(merged.get("ws_path") or DEFAULT_COZE_WS_PATH)
        if not ws_path.startswith("/"):
            ws_path = f"/{ws_path}"

        chat_path = str(merged.get("chat_path") or DEFAULT_COZE_CHAT_PATH)
        if not chat_path.startswith("/"):
            chat_path = f"/{chat_path}"

        submit_tool_path = str(
            merged.get("submit_tool_outputs_path") or DEFAULT_COZE_SUBMIT_TOOL_PATH
        )
        if not submit_tool_path.startswith("/"):
            submit_tool_path = f"/{submit_tool_path}"

        merged["bot_id"] = abi_bot_id
        merged["coze_bot_id"] = str(raw_coze_bot_id).strip() if raw_coze_bot_id else None
        merged["api_base"] = api_base
        merged["ws_base"] = ws_base
        merged["ws_path"] = ws_path
        merged["chat_path"] = chat_path
        merged["submit_tool_outputs_path"] = submit_tool_path
        merged["access_token"] = access_token
        merged["refresh_token"] = refresh_token

        try:
            return cls.model_validate(merged)
        except Exception as exc:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"Coze 配置参数校验失败: {sanitize_coze_text(str(exc), secrets=known_secrets)}",
                cause=exc,
            ) from exc

    @property
    def secret_values(self) -> tuple[str, ...]:
        """返回需要显式脱敏的非空密钥集合。"""
        items: list[str] = []
        if self.access_token:
            items.append(self.access_token)
        if self.refresh_token:
            items.append(self.refresh_token)
        return tuple(items)

    def sanitize_text(self, text: str) -> str:
        """使用当前实例密钥集合执行双重脱敏。"""
        return sanitize_coze_text(text, secrets=self.secret_values)

    def auth_headers(self) -> dict[str, str]:
        """构造 Bearer 鉴权请求头（仅在请求发起瞬间组装，禁止打印日志）。"""
        return {"Authorization": f"Bearer {self.access_token}"}

    def build_ws_url(self) -> str:
        """拼接完整 WebSocket 端点地址，若 ws_base 已包含目标路径则避免重复拼接。"""
        base = self.ws_base.rstrip("/")
        path = self.ws_path if self.ws_path.startswith("/") else f"/{self.ws_path}"
        if base.endswith(path):
            return base
        return f"{base}{path}"

    def build_http_url(self, path: str) -> str:
        """拼接完整 HTTP 端点地址。"""
        clean_path = path if path.startswith("/") else f"/{path}"
        return f"{self.api_base.rstrip('/')}{clean_path}"

    def __repr__(self) -> str:
        masked_access = mask_secret(self.access_token) if self.access_token else ""
        masked_refresh = mask_secret(self.refresh_token) if self.refresh_token else ""
        return (
            f"CozeConfig(bot_id={self.bot_id!r}, api_base={self.api_base!r}, "
            f"ws_base={self.ws_base!r}, ws_path={self.ws_path!r}, "
            f"access_token={masked_access!r}, refresh_token={masked_refresh!r}, "
            f"echo_session={self.echo_session!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


__all__ = [
    "CozeConfig",
    "DEFAULT_COZE_API_BASE",
    "DEFAULT_COZE_CHAT_PATH",
    "DEFAULT_COZE_SUBMIT_TOOL_PATH",
    "DEFAULT_COZE_WS_PATH",
    "derive_ws_base",
    "is_loopback_url",
    "normalize_http_base",
    "normalize_ws_base",
]
