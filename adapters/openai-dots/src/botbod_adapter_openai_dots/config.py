"""OpenAI Dots 适配器配置模型、别名归一化与敏感凭据脱敏。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._sdk_compat import botbod_adapter_sdk

mask_secret = botbod_adapter_sdk.mask_secret
redact_text = botbod_adapter_sdk.redact_text

DEFAULT_SLACK_API_BASE_URL = "https://slack.com/api"
DEFAULT_TRANSPORT_BACKEND = "slack_bridge"
DEFAULT_TIMESTAMP_TOLERANCE_S = 300
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_DELAY_S = 0.25
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_EVENT_TEXT_BYTES = 4096
DEFAULT_MAX_CARD_BODY_CHARS = 2048


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_non_empty_str(data: Mapping[str, Any], *keys: str) -> str | None:
    """按优先级依次读取配置键，先执行空白裁剪再判空，防止纯空白主字段短路跳过别名。"""
    for key in keys:
        if key in data:
            cleaned = _clean_optional_str(data.get(key))
            if cleaned is not None:
                return cleaned
    return None


def _normalize_channel_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items: Iterable[Any]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = raw
    else:
        raise ValueError("allowed_channel_ids 必须为字符串列表或逗号分隔字符串")

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


class OpenAIDotsConfig(BaseModel):
    """OpenAI Dots 适配器配置模型（支持黑盒别名兼容与全字段脱敏展示）。"""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    bot_id: str = Field(default="openai-dots", min_length=3, max_length=64)
    transport_backend: str = Field(default=DEFAULT_TRANSPORT_BACKEND, min_length=1)

    # Slack 桥接配置
    slack_api_base_url: str = Field(default=DEFAULT_SLACK_API_BASE_URL, min_length=1)
    bot_token: str | None = None
    signing_secret: str | None = None
    verification_token: str | None = None
    default_channel_id: str | None = None
    allowed_channel_ids: list[str] = Field(default_factory=list)
    self_bot_id: str | None = None
    self_user_id: str | None = None
    self_bot_user_id: str | None = None
    dots_bot_id: str | None = None

    # 传输健壮性与限制配置
    max_retries: int = Field(default=DEFAULT_MAX_RETRIES, ge=0, le=10)
    retry_delay_s: float = Field(default=DEFAULT_RETRY_DELAY_S, ge=0.0, le=30.0)
    timeout_s: float = Field(default=DEFAULT_TIMEOUT_S, gt=0.0, le=120.0)
    timestamp_tolerance_s: int = Field(default=DEFAULT_TIMESTAMP_TOLERANCE_S, ge=0, le=3600)
    max_event_text_bytes: int = Field(default=DEFAULT_MAX_EVENT_TEXT_BYTES, ge=64, le=65536)
    max_card_body_chars: int = Field(default=DEFAULT_MAX_CARD_BODY_CHARS, ge=64, le=2048)

    # 预留官方原生个人对话 API 配置
    native_api_base_url: str | None = None
    native_api_key: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        normalized = dict(data)

        # 归一化 Slack API 基础地址别名（主字段空白时继续回退有效别名）
        base_keys = ("slack_api_base_url", "slack_api_base", "api_base_url", "endpoint")
        if any(key in normalized for key in base_keys):
            cleaned_base = _first_non_empty_str(normalized, *base_keys)
            if cleaned_base is not None:
                normalized["slack_api_base_url"] = cleaned_base
            else:
                normalized.pop("slack_api_base_url", None)

        # 归一化默认频道别名（主字段空白时继续回退有效别名）
        channel_keys = ("default_channel_id", "default_channel", "channel", "channel_id")
        if any(key in normalized for key in channel_keys):
            normalized["default_channel_id"] = _first_non_empty_str(normalized, *channel_keys)

        # 归一化允许频道白名单别名
        if "allowed_channel_ids" in normalized or "allowed_channels" in normalized:
            primary_channels = (
                _normalize_channel_list(normalized.get("allowed_channel_ids"))
                if "allowed_channel_ids" in normalized
                else []
            )
            if primary_channels:
                normalized["allowed_channel_ids"] = primary_channels
            elif "allowed_channels" in normalized:
                normalized["allowed_channel_ids"] = _normalize_channel_list(
                    normalized.get("allowed_channels")
                )
            else:
                normalized["allowed_channel_ids"] = []

        # 归一化自身机器人/用户标识别名
        raw_self_bot_user = _clean_optional_str(normalized.get("self_bot_user_id"))
        raw_self_user = _clean_optional_str(normalized.get("self_user_id"))
        raw_self_bot = _clean_optional_str(normalized.get("self_bot_id"))

        if raw_self_bot_user is not None:
            normalized["self_bot_user_id"] = raw_self_bot_user
            if raw_self_user is None:
                raw_self_user = raw_self_bot_user
        if raw_self_user is not None:
            normalized["self_user_id"] = raw_self_user
        if raw_self_bot is not None:
            normalized["self_bot_id"] = raw_self_bot

        # 清洗涉密字符串与可选字段空白
        for key in (
            "bot_token",
            "signing_secret",
            "verification_token",
            "dots_bot_id",
            "native_api_base_url",
            "native_api_key",
        ):
            if key in normalized:
                normalized[key] = _clean_optional_str(normalized.get(key))

        if "transport_backend" in normalized:
            backend = _clean_optional_str(normalized.get("transport_backend"))
            normalized["transport_backend"] = backend or DEFAULT_TRANSPORT_BACKEND

        return normalized

    @property
    def slack_api_base(self) -> str:
        """兼容别名的只读属性：返回归一化后的 Slack API 基础地址。"""
        return self.slack_api_base_url

    @property
    def default_channel(self) -> str | None:
        """兼容别名的只读属性：返回默认频道 ID。"""
        return self.default_channel_id

    @property
    def allowed_channels(self) -> list[str]:
        """兼容别名的只读属性：返回允许频道白名单列表。"""
        return list(self.allowed_channel_ids)

    @property
    def effective_allowed_channels(self) -> frozenset[str]:
        """计算生效中的入站频道白名单；未配置允许列表时退回包含默认频道。"""
        if self.allowed_channel_ids:
            return frozenset(self.allowed_channel_ids)
        if self.default_channel_id:
            return frozenset({self.default_channel_id})
        return frozenset()

    def known_secrets(self) -> tuple[str, ...]:
        """收集当前配置中的所有非空敏感凭据，用于日志与异常双保险脱敏。"""
        secrets: list[str] = []
        for candidate in (
            self.bot_token,
            self.signing_secret,
            self.verification_token,
            self.native_api_key,
        ):
            if candidate and candidate not in secrets:
                secrets.append(candidate)
        return tuple(secrets)

    def redact_sensitive_text(self, text: str) -> str:
        """对任意文本执行标准模式脱敏、已知凭据屏蔽与截断边界尾部前缀碎片清除。"""
        sanitized = redact_text(text)
        for secret in self.known_secrets():
            if len(secret) >= 6 and secret in sanitized:
                sanitized = sanitized.replace(secret, "***")
            if len(secret) >= 8:
                # 消除跨 512 字符截断边界（含尾部 "..."）残留的密钥前缀碎片
                has_ellipsis = sanitized.endswith("...")
                candidates: list[tuple[str, str]] = [(sanitized, "")]
                if has_ellipsis:
                    candidates.insert(0, (sanitized[:-3], "..."))
                replaced = False
                for body, suffix in candidates:
                    max_k = min(len(secret) - 1, len(body))
                    for k in range(max_k, 7, -1):
                        if body.endswith(secret[:k]):
                            sanitized = f"{body[:-k]}***{suffix}"
                            replaced = True
                            break
                    if replaced:
                        break
        return sanitized

    def to_redacted_dict(self) -> dict[str, Any]:
        """导出脱敏后的配置字典，确保任何涉密字段只展示掩码。"""
        return {
            "bot_id": self.bot_id,
            "transport_backend": self.transport_backend,
            "slack_api_base_url": self.slack_api_base_url,
            "bot_token": mask_secret(self.bot_token) if self.bot_token else None,
            "signing_secret": mask_secret(self.signing_secret) if self.signing_secret else None,
            "verification_token": (
                mask_secret(self.verification_token) if self.verification_token else None
            ),
            "default_channel_id": self.default_channel_id,
            "allowed_channel_ids": list(self.allowed_channel_ids),
            "self_bot_id": self.self_bot_id,
            "self_user_id": self.self_user_id,
            "dots_bot_id": self.dots_bot_id,
            "max_retries": self.max_retries,
            "retry_delay_s": self.retry_delay_s,
            "timeout_s": self.timeout_s,
            "native_api_base_url": self.native_api_base_url,
            "native_api_key": mask_secret(self.native_api_key) if self.native_api_key else None,
        }

    def __repr__(self) -> str:
        masked = self.to_redacted_dict()
        return (
            "OpenAIDotsConfig("
            f"bot_id={masked['bot_id']!r}, "
            f"transport_backend={masked['transport_backend']!r}, "
            f"slack_api_base_url={masked['slack_api_base_url']!r}, "
            f"default_channel_id={masked['default_channel_id']!r}, "
            f"allowed_channel_ids={masked['allowed_channel_ids']!r}, "
            f"bot_token={masked['bot_token']!r}, "
            f"signing_secret={masked['signing_secret']!r}, "
            f"verification_token={masked['verification_token']!r}, "
            f"native_api_key={masked['native_api_key']!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


DotsConfig = OpenAIDotsConfig

__all__ = [
    "DEFAULT_MAX_CARD_BODY_CHARS",
    "DEFAULT_MAX_EVENT_TEXT_BYTES",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_DELAY_S",
    "DEFAULT_SLACK_API_BASE_URL",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_TIMESTAMP_TOLERANCE_S",
    "DEFAULT_TRANSPORT_BACKEND",
    "DotsConfig",
    "OpenAIDotsConfig",
]
