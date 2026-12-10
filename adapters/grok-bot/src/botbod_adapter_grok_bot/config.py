"""xAI Grok Bot 适配器配置模型、环境变量回退与全链路凭据脱敏。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Literal

from botbod_adapter_sdk.errors import (
    AdapterError,
    AdapterErrorCode,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .redaction import (
    GROK_SENSITIVE_KEYS,
    format_validation_error,
    redact_grok_mapping,
)

_ENV_MAP: dict[str, tuple[str, ...]] = {
    "transport": ("BOTBOD_GROK_TRANSPORT",),
    "webhook_auth_mode": ("BOTBOD_GROK_WEBHOOK_AUTH_MODE",),
    "webhook_url": ("BOTBOD_GROK_WEBHOOK_URL",),
    "webhook_secret": ("BOTBOD_GROK_WEBHOOK_SECRET",),
    "webhook_bearer_token": ("BOTBOD_GROK_WEBHOOK_BEARER_TOKEN",),
    "secondary_secret": (
        "BOTBOD_GROK_SECONDARY_SECRET",
        "BOTBOD_GROK_WEBHOOK_SECONDARY_SECRET",
    ),
    "tolerance_seconds": (
        "BOTBOD_GROK_TOLERANCE_SECONDS",
        "BOTBOD_GROK_WEBHOOK_TOLERANCE_SECONDS",
    ),
    "max_retries": ("BOTBOD_GROK_MAX_RETRIES",),
    "timeout_s": ("BOTBOD_GROK_TIMEOUT_S", "BOTBOD_GROK_REQUEST_TIMEOUT_S"),
    "base_retry_delay_s": ("BOTBOD_GROK_BASE_RETRY_DELAY_S",),
    "max_body_bytes": ("BOTBOD_GROK_MAX_BODY_BYTES",),
    "max_error_bytes": ("BOTBOD_GROK_MAX_ERROR_BYTES",),
    "api_base_url": ("BOTBOD_GROK_API_BASE_URL",),
    "api_key": ("BOTBOD_GROK_API_KEY",),
    "slack_fallback_enabled": ("BOTBOD_GROK_SLACK_FALLBACK_ENABLED",),
    "slack_api_base": ("BOTBOD_GROK_SLACK_API_BASE",),
    "slack_bot_token": ("BOTBOD_GROK_SLACK_BOT_TOKEN",),
    "slack_signing_secret": ("BOTBOD_GROK_SLACK_SIGNING_SECRET",),
    "slack_verification_token": ("BOTBOD_GROK_SLACK_VERIFICATION_TOKEN",),
    "slack_channel": ("BOTBOD_GROK_SLACK_CHANNEL", "BOTBOD_GROK_SLACK_CHANNEL_ID"),
    "slack_thread_ts": ("BOTBOD_GROK_SLACK_THREAD_TS",),
    "slack_bot_user_id": ("BOTBOD_GROK_SLACK_BOT_USER_ID",),
}

_ALIASES: dict[str, str] = {
    "bearer_token": "webhook_bearer_token",
    "webhook_secondary_secret": "secondary_secret",
    "webhook_tolerance_seconds": "tolerance_seconds",
    "request_timeout_s": "timeout_s",
    "slack_channel_id": "slack_channel",
}


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _read_env_fallback(env_names: tuple[str, ...]) -> str | None:
    for env_key in env_names:
        if env_key in os.environ:
            return os.environ[env_key]
    return None


class GrokBotConfig(BaseModel):
    """xAI Grok Bot 适配器运行时配置，支持别名兼容、环境变量回退与强制脱敏输出。"""

    model_config = ConfigDict(extra="ignore")

    transport: Literal["webhook", "slack_thread"] = "webhook"
    webhook_auth_mode: Literal["standard_webhook", "bearer"] = "standard_webhook"
    webhook_url: str = ""
    webhook_secret: str = ""
    webhook_bearer_token: str = ""
    secondary_secret: str = ""
    tolerance_seconds: int = Field(default=300, ge=0)
    max_retries: int = Field(default=2, ge=0, le=10)
    timeout_s: float = Field(default=1.5, ge=0.1, le=30.0)
    base_retry_delay_s: float = Field(default=0.1, ge=0.0, le=5.0)
    max_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    max_error_bytes: int = Field(default=64 * 1024, ge=1024)
    api_base_url: str = ""
    api_key: str = ""

    slack_fallback_enabled: bool = False
    slack_api_base: str = ""
    slack_bot_token: str = ""
    slack_signing_secret: str = ""
    slack_verification_token: str = ""
    slack_channel: str = ""
    slack_thread_ts: str = ""
    slack_bot_user_id: str = ""

    @field_validator("webhook_auth_mode", mode="before")
    @classmethod
    def _normalize_webhook_auth_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @model_validator(mode="after")
    def _sync_transport_flags(self) -> GrokBotConfig:
        if self.slack_fallback_enabled and self.transport == "webhook":
            self.transport = "slack_thread"
        elif self.transport == "slack_thread":
            self.slack_fallback_enabled = True
        self.webhook_url = self.webhook_url.strip()
        self.webhook_secret = self.webhook_secret.strip()
        self.webhook_bearer_token = self.webhook_bearer_token.strip()
        self.secondary_secret = self.secondary_secret.strip()
        if (
            "webhook_auth_mode" not in self.model_fields_set
            and self.webhook_bearer_token
            and not self.webhook_secret
        ):
            self.webhook_auth_mode = "bearer"
        self.api_base_url = self.api_base_url.strip()
        self.api_key = self.api_key.strip()
        self.slack_api_base = self.slack_api_base.strip()
        self.slack_bot_token = self.slack_bot_token.strip()
        self.slack_signing_secret = self.slack_signing_secret.strip()
        self.slack_verification_token = self.slack_verification_token.strip()
        self.slack_channel = self.slack_channel.strip()
        self.slack_thread_ts = self.slack_thread_ts.strip()
        self.slack_bot_user_id = self.slack_bot_user_id.strip()
        return self

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | GrokBotConfig | None = None) -> GrokBotConfig:
        """从配置映射表或已有实例加载配置，并在缺省键上安全回退环境变量。"""
        if isinstance(raw, cls):
            return raw

        source = dict(raw or {})
        merged: dict[str, Any] = {}

        # 1. 先按主键与兼容别名采集显式传入的配置，确保显式空值不被环境变量覆盖
        for key, val in source.items():
            canonical = _ALIASES.get(key, key)
            if canonical in merged and key != canonical:
                continue
            if val is not None:
                merged[canonical] = val

        # 2. 对未显式提供的配置项回退环境变量
        for canonical, env_names in _ENV_MAP.items():
            if canonical not in merged:
                env_val = _read_env_fallback(env_names)
                if env_val is not None:
                    merged[canonical] = (
                        _parse_bool(env_val) if canonical == "slack_fallback_enabled" else env_val
                    )

        # 3. 协调 transport 与 slack_fallback_enabled 显式配置冲突边界
        if (
            "slack_fallback_enabled" in merged
            and _parse_bool(merged["slack_fallback_enabled"])
            and "transport" not in merged
        ):
            merged["transport"] = "slack_thread"

        try:
            return cls.model_validate(merged)
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"GrokBotConfig 配置校验失败: {format_validation_error(exc, config=merged)}",
                retryable=False,
                cause=exc,
            ) from exc

    def active_webhook_secrets(self) -> list[str]:
        """返回用于入站验签的非空密钥列表（主密钥优先，备用密钥用于轮转兼容）。"""
        secrets: list[str] = []
        if self.webhook_secret:
            secrets.append(self.webhook_secret)
        if self.secondary_secret and self.secondary_secret not in secrets:
            secrets.append(self.secondary_secret)
        return secrets

    def redacted_dict(self) -> dict[str, Any]:
        """导出经全量脱敏后的配置字典，确保任何密钥、令牌与 URL 凭据永不以明文出现。"""
        return redact_grok_mapping(
            self.model_dump(mode="python"),
            config=self,
        )

    def __repr__(self) -> str:
        safe = self.redacted_dict()
        return f"GrokBotConfig(transport={safe['transport']!r}, data={safe!r})"

    def __str__(self) -> str:
        return self.__repr__()


__all__ = ["GROK_SENSITIVE_KEYS", "GrokBotConfig"]
