"""通用 Webhook 适配器配置校验、脱敏与 HMAC-SHA256 签名辅助模块。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_DEFAULT_REPLY_KEYS: tuple[str, ...] = (
    "reply",
    "text",
    "answer",
    "message",
    "output",
    "content",
    "response",
)


def compute_hmac_sha256_signature(secret: str, body_bytes: bytes) -> str:
    """计算形如 sha256=<hex> 的标准 HMAC-SHA256 请求体签名。"""
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_sha256_signature(secret: str, body_bytes: bytes, raw_header: str) -> bool:
    """常量时间校验入站 HMAC-SHA256 签名（兼容带或不带 sha256= 前缀）。"""
    clean = raw_header.strip()
    if not clean or not secret:
        return False
    expected_hex = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    provided_hex = clean[7:].strip() if clean.lower().startswith("sha256=") else clean
    return hmac.compare_digest(
        expected_hex.lower().encode("utf-8"),
        provided_hex.lower().encode("utf-8"),
    )


def is_loopback_url(url: str) -> bool:
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


class GenericWebhookConfig(BaseModel):
    """通用双向 Webhook 适配器运行时配置（支持自定义多实例 bot_id 与凭据脱敏）。"""

    model_config = ConfigDict(extra="ignore")

    bot_id: str = "generic-webhook"
    webhook_url: str = ""
    auth_mode: Literal["none", "bearer", "custom_header", "hmac_sha256"] = "bearer"
    auth_token: str = ""
    auth_header_name: str = "X-Webhook-Token"
    hmac_secret: str = ""
    hmac_header_name: str = "X-BotBod-Signature"
    response_mode: Literal["auto", "sync", "async_callback"] = "auto"
    text_field: str = "text"
    reply_json_path: str = ""
    health_url: str = ""
    extra_headers_json: str = ""
    timeout_s: float = Field(default=15.0, ge=0.5, le=60.0)
    max_body_bytes: int = Field(default=1024 * 1024, ge=1024)

    @field_validator("auth_mode", "response_mode", mode="before")
    @classmethod
    def _norm_lower(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any] | GenericWebhookConfig | None = None,
    ) -> GenericWebhookConfig:
        if isinstance(raw, cls):
            return raw
        data = dict(raw or {})
        raw_bot_id = str(data.get("bot_id") or "generic-webhook").strip() or "generic-webhook"
        is_builtin_instance = raw_bot_id == "generic-webhook"
        # 兼容 endpoint_url 别名
        if not data.get("webhook_url") and data.get("endpoint_url"):
            data["webhook_url"] = data["endpoint_url"]
        # 仅对内置默认实例回退进程环境变量，严防自定义多实例静默串味继承他人 URL 或密钥
        if is_builtin_instance:
            if not data.get("webhook_url"):
                env_url = os.environ.get("BOTBOD_GENERIC_WEBHOOK_URL", "").strip()
                if env_url:
                    data["webhook_url"] = env_url
            if not data.get("auth_token"):
                env_tok = os.environ.get("BOTBOD_GENERIC_WEBHOOK_TOKEN", "").strip()
                if env_tok:
                    data["auth_token"] = env_tok
            if not data.get("hmac_secret"):
                env_sec = os.environ.get("BOTBOD_GENERIC_WEBHOOK_HMAC_SECRET", "").strip()
                if env_sec:
                    data["hmac_secret"] = env_sec

        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if v is not None:
                cleaned[k] = v.strip() if isinstance(v, str) else v

        try:
            cfg = cls.model_validate(cleaned)
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"通用 Webhook 配置参数非法: {exc.error_count()} 项校验未通过",
                retryable=False,
                cause=exc,
            ) from exc

        # 若配置了 URL，必须为合法 http/https 且不含内嵌账密
        url_fields = (
            ("webhook_url", cfg.webhook_url),
            ("health_url", cfg.health_url),
        )
        for field_name, url_val in url_fields:
            if url_val:
                parsed = urlsplit(url_val)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        f"{field_name} 必须为合法 http:// 或 https:// 地址",
                        retryable=False,
                    )
                if parsed.username or parsed.password:
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        f"{field_name} 禁止在地址中内嵌账号密码，请使用鉴权配置字段",
                        retryable=False,
                    )
        return cfg

    def parsed_extra_headers(self) -> dict[str, str]:
        if not self.extra_headers_json:
            return {}
        try:
            obj = json.loads(self.extra_headers_json)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "extra_headers_json 必须为合法 JSON 对象字符串",
                retryable=False,
                cause=exc,
            ) from exc
        if not isinstance(obj, dict):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "extra_headers_json 顶层必须为 JSON 对象",
                retryable=False,
            )
        out: dict[str, str] = {}
        for k, v in obj.items():
            key = str(k).strip()
            if key and "\r" not in key and "\n" not in key:
                val = str(v).strip()
                if "\r" not in val and "\n" not in val:
                    out[key] = val
        return out

    def secret_values(self) -> tuple[str, ...]:
        return tuple(s for s in (self.auth_token, self.hmac_secret) if s)

    def sanitize_text(self, text: str, *, max_length: int = 400) -> str:
        safe = str(text or "")
        for sec in self.secret_values():
            if sec and sec in safe:
                safe = safe.replace(sec, "***")
        return safe[:max_length]

    def __repr__(self) -> str:
        return (
            f"GenericWebhookConfig(bot_id={self.bot_id!r}, "
            f"webhook_url={self.webhook_url!r}, auth_mode={self.auth_mode!r}, "
            f"response_mode={self.response_mode!r}, "
            f"auth_token={'***' if self.auth_token else ''!r}, "
            f"hmac_secret={'***' if self.hmac_secret else ''!r})"
        )


def extract_reply_text(data: Any, *, reply_json_path: str = "") -> str:
    """按自定义点分路径或常见回复键顺序从同步 JSON 响应提取 Bot 回复文本。"""
    if isinstance(data, str):
        return data.strip()
    if not isinstance(data, Mapping):
        return ""
    if reply_json_path.strip():
        cursor: Any = data
        for seg in reply_json_path.strip().split("."):
            if isinstance(cursor, Mapping) and seg in cursor:
                cursor = cursor[seg]
            else:
                cursor = None
                break
        if isinstance(cursor, str) and cursor.strip():
            return cursor.strip()
    for key in _DEFAULT_REPLY_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    nested_data = data.get("data")
    if isinstance(nested_data, Mapping):
        for key in _DEFAULT_REPLY_KEYS:
            val = nested_data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


__all__ = [
    "GenericWebhookConfig",
    "compute_hmac_sha256_signature",
    "extract_reply_text",
    "is_loopback_url",
    "verify_hmac_sha256_signature",
]
