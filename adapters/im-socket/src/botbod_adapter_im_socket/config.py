"""免公网穿透 IM 长连适配器配置校验、凭据完整性判断与全链路脱敏。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


def is_loopback_url(url: str) -> bool:
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


class ImSocketConfig(BaseModel):
    """Telegram 长轮询与 Slack Socket Mode 免穿透适配器配置模型。"""

    model_config = ConfigDict(extra="ignore")

    bot_id: str = "im-socket"
    provider: Literal["telegram_polling", "slack_socket"] = "telegram_polling"

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_poll_timeout_s: int = Field(default=20, ge=1, le=50)

    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_channel_id: str = ""
    slack_api_base: str = "https://slack.com/api"
    slack_thread_ts: str = ""
    slack_bot_user_id: str = ""

    message_prefix: str = ""
    timeout_s: float = Field(default=15.0, ge=0.5, le=60.0)
    auto_start_listener: bool = True

    @field_validator("provider", mode="before")
    @classmethod
    def _norm_provider(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any] | ImSocketConfig | None = None,
    ) -> ImSocketConfig:
        if isinstance(raw, cls):
            return raw
        data = dict(raw or {})
        raw_bot_id = str(data.get("bot_id") or "im-socket").strip() or "im-socket"
        # 仅内置默认实例回退全局环境变量，确保控制台新建的多实例严格隔离不串密钥
        if raw_bot_id == "im-socket":
            env_fallbacks = {
                "provider": "BOTBOD_IM_SOCKET_PROVIDER",
                "telegram_bot_token": "BOTBOD_TELEGRAM_BOT_TOKEN",
                "telegram_chat_id": "BOTBOD_TELEGRAM_CHAT_ID",
                "telegram_api_base": "BOTBOD_TELEGRAM_API_BASE",
                "slack_bot_token": "BOTBOD_SLACK_BOT_TOKEN",
                "slack_app_token": "BOTBOD_SLACK_APP_TOKEN",
                "slack_channel_id": "BOTBOD_SLACK_CHANNEL_ID",
                "slack_api_base": "BOTBOD_SLACK_API_BASE",
                "slack_thread_ts": "BOTBOD_SLACK_THREAD_TS",
                "slack_bot_user_id": "BOTBOD_SLACK_BOT_USER_ID",
            }
            for field_name, env_key in env_fallbacks.items():
                if not data.get(field_name):
                    env_val = os.environ.get(env_key, "").strip()
                    if env_val:
                        data[field_name] = env_val

        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if v is not None:
                cleaned[k] = v.strip() if isinstance(v, str) else v

        try:
            cfg = cls.model_validate(cleaned)
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"IM 长连适配器配置校验失败: {exc.error_count()} 项非法",
                retryable=False,
                cause=exc,
            ) from exc

        for field_name, base_url in (
            ("telegram_api_base", cfg.telegram_api_base),
            ("slack_api_base", cfg.slack_api_base),
        ):
            parsed = urlsplit(base_url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"{field_name} 必须为合法 http:// 或 https:// 地址",
                    retryable=False,
                )
        cfg.telegram_api_base = cfg.telegram_api_base.rstrip("/")
        cfg.slack_api_base = cfg.slack_api_base.rstrip("/")
        return cfg

    def is_configured(self) -> bool:
        """判断是否已具备启动免穿透长连/轮询所需的最小凭据。"""
        if self.provider == "telegram_polling":
            return bool(self.telegram_bot_token and self.telegram_chat_id)
        return bool(self.slack_bot_token and self.slack_app_token and self.slack_channel_id)

    def secret_values(self) -> tuple[str, ...]:
        return tuple(
            s
            for s in (self.telegram_bot_token, self.slack_bot_token, self.slack_app_token)
            if s
        )

    def sanitize_text(self, text: str, *, max_length: int = 400) -> str:
        safe = str(text or "")
        for sec in self.secret_values():
            if sec and sec in safe:
                safe = safe.replace(sec, "***")
        return safe[:max_length]

    def __repr__(self) -> str:
        return (
            f"ImSocketConfig(bot_id={self.bot_id!r}, provider={self.provider!r}, "
            f"telegram_chat_id={self.telegram_chat_id!r}, "
            f"slack_channel_id={self.slack_channel_id!r}, "
            f"configured={self.is_configured()})"
        )


__all__ = ["ImSocketConfig", "is_loopback_url"]
