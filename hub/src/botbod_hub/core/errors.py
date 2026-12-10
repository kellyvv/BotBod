"""BotBod 中枢核心统一错误码枚举与结构化异常定义。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from botbod_hub.security.errors import (
    InternalSecurityErrorCode,
    SecurityPolicyError,
)
from botbod_hub.security.redaction import mask_secrets

MAX_CORE_ERROR_MESSAGE_LENGTH = 512
_TRUNCATE_MARKER = "...<truncated>"


def clean_surrogates_and_nulls(raw_text: str) -> str:
    """将孤立 UTF-16 代理项转为合法 Unicode 替代符，并剔除空字节 \\x00。"""
    if not raw_text:
        return ""
    return raw_text.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "")


def sanitize_core_text(
    raw_text: str | None,
    *,
    max_chars: int | None = None,
    fallback: str = "",
    strip_whitespace: bool = False,
) -> str:
    """统一清洗孤立代理项与 \\x00、执行密钥脱敏并严格按 max_chars 预留截断后缀长度。"""
    text = "" if raw_text is None else str(raw_text)
    if strip_whitespace:
        text = text.strip()
    text = clean_surrogates_and_nulls(text)
    if not text:
        return fallback

    # 先在较大上限下完成全量密钥脱敏，再执行精确预留后缀长度的有界截断
    masked = mask_secrets(text)
    if max_chars is not None and max_chars > 0 and len(masked) > max_chars:
        if max_chars > len(_TRUNCATE_MARKER):
            budget = max_chars - len(_TRUNCATE_MARKER)
            clipped = mask_secrets(masked, max_chars=budget)
            if len(clipped) > max_chars:
                clipped = clipped[:budget] + _TRUNCATE_MARKER
            masked = clipped
        else:
            masked = masked[:max_chars]

    if not masked and fallback:
        return fallback
    return masked


def sanitize_core_value(value: Any) -> Any:
    """递归清洗字典/列表/元组中字符串元素的孤立代理项与 \\x00。"""
    if isinstance(value, str):
        return clean_surrogates_and_nulls(value)
    if isinstance(value, dict):
        return {
            (clean_surrogates_and_nulls(k) if isinstance(k, str) else k): sanitize_core_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_core_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_core_value(item) for item in value)
    return value


class CoreErrorCode(StrEnum):
    """中枢核心路由器、状态机、记忆与插件加载错误码枚举。"""

    BOT_NOT_FOUND = "BOT_NOT_FOUND"
    DEVICE_NOT_REGISTERED = "DEVICE_NOT_REGISTERED"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    POLICY_DENIED = "POLICY_DENIED"
    CORE_NOT_STARTED = "CORE_NOT_STARTED"
    MEDIA_PIPELINE_ERROR = "MEDIA_PIPELINE_ERROR"
    OFFLINE_QUEUE_FAILED = "OFFLINE_QUEUE_FAILED"
    DEVICE_INVOKE_TIMEOUT = "DEVICE_INVOKE_TIMEOUT"
    ADAPTER_DISPATCH_ERROR = "ADAPTER_DISPATCH_ERROR"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    APPROVAL_FAILED = "APPROVAL_FAILED"
    PLUGIN_LOAD_ERROR = "PLUGIN_LOAD_ERROR"


# 核心错误码 -> (建议 HTTP 状态码, 是否可重试, 对应 Adapter-ABI 错误码, 对应内部安全错误码)
_CORE_ERROR_METADATA: dict[
    CoreErrorCode, tuple[int, bool, str, InternalSecurityErrorCode]
] = {
    CoreErrorCode.BOT_NOT_FOUND: (
        404,
        False,
        "INVALID_TURN_CONTEXT",
        InternalSecurityErrorCode.POLICY_BLOCKED,
    ),
    CoreErrorCode.DEVICE_NOT_REGISTERED: (
        404,
        False,
        "INVALID_TURN_CONTEXT",
        InternalSecurityErrorCode.DEVICE_NOT_FOUND,
    ),
    CoreErrorCode.DEVICE_OFFLINE: (
        503,
        True,
        "BRIDGE_DISCONNECTED",
        InternalSecurityErrorCode.DEVICE_OFFLINE,
    ),
    CoreErrorCode.INVALID_STATE_TRANSITION: (
        409,
        False,
        "PROTOCOL_ERROR",
        InternalSecurityErrorCode.POLICY_BLOCKED,
    ),
    CoreErrorCode.POLICY_DENIED: (
        403,
        False,
        "PERMISSION_DENIED",
        InternalSecurityErrorCode.POLICY_DENIED,
    ),
    CoreErrorCode.CORE_NOT_STARTED: (
        503,
        True,
        "UPSTREAM_UNAVAILABLE",
        InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
    ),
    CoreErrorCode.MEDIA_PIPELINE_ERROR: (
        502,
        True,
        "INTERNAL_ERROR",
        InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
    ),
    CoreErrorCode.OFFLINE_QUEUE_FAILED: (
        422,
        False,
        "PROTOCOL_ERROR",
        InternalSecurityErrorCode.POLICY_BLOCKED,
    ),
    CoreErrorCode.DEVICE_INVOKE_TIMEOUT: (
        504,
        True,
        "UPSTREAM_TIMEOUT",
        InternalSecurityErrorCode.APPROVAL_TIMEOUT,
    ),
    CoreErrorCode.ADAPTER_DISPATCH_ERROR: (
        502,
        True,
        "UPSTREAM_UNAVAILABLE",
        InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
    ),
    CoreErrorCode.INVALID_ARGUMENT: (
        400,
        False,
        "PROTOCOL_ERROR",
        InternalSecurityErrorCode.POLICY_BLOCKED,
    ),
    CoreErrorCode.APPROVAL_FAILED: (
        403,
        False,
        "APPROVAL_EXPIRED",
        InternalSecurityErrorCode.POLICY_BLOCKED,
    ),
    CoreErrorCode.PLUGIN_LOAD_ERROR: (
        500,
        False,
        "INTERNAL_ERROR",
        InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
    ),
}


def _sanitize_error_message(raw_message: str, fallback: str) -> str:
    return sanitize_core_text(
        raw_message,
        max_chars=MAX_CORE_ERROR_MESSAGE_LENGTH,
        fallback=fallback,
        strip_whitespace=True,
    )


class CoreError(Exception):
    """BotBod 中枢核心统一结构化异常，支持确定性映射到各协议标准错误体。"""

    def __init__(
        self,
        code: CoreErrorCode | str,
        message: str,
        *,
        node_id: str | None = None,
        bot_id: str | None = None,
        http_status: int | None = None,
        retryable: bool | None = None,
        security_error_code: InternalSecurityErrorCode | None = None,
        detail: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        if isinstance(code, CoreErrorCode):
            resolved = code
        else:
            try:
                resolved = CoreErrorCode(str(code))
            except ValueError:
                resolved = CoreErrorCode.INVALID_ARGUMENT

        default_status, default_retryable, abi_code, sec_code = _CORE_ERROR_METADATA[resolved]
        self.code: CoreErrorCode = resolved
        self.message: str = _sanitize_error_message(message, str(resolved))
        self.node_id: str | None = (
            node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        )
        self.bot_id: str | None = (
            bot_id.strip() if isinstance(bot_id, str) and bot_id.strip() else None
        )
        self.http_status: int = default_status if http_status is None else int(http_status)
        self.retryable: bool = default_retryable if retryable is None else bool(retryable)
        self.abi_error_code: str = abi_code
        self.security_error_code: InternalSecurityErrorCode = (
            security_error_code if security_error_code is not None else sec_code
        )
        self.detail: dict[str, Any] = dict(detail or {})
        self.cause: BaseException | None = cause
        super().__init__(f"[{resolved}] {self.message}")

    def to_error_dict(self) -> dict[str, Any]:
        """导出供南向网关与 HTTP 控制面消费的标准核心错误字典。"""
        payload: dict[str, Any] = {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
            "http_status": self.http_status,
        }
        if self.node_id is not None:
            payload["node_id"] = self.node_id
        if self.bot_id is not None:
            payload["bot_id"] = self.bot_id
        if self.detail:
            payload["detail"] = self.detail
        return payload

    def to_adapter_error_envelope(
        self,
        *,
        retry_after_ms: int | None = None,
        upstream_status: int | None = None,
    ) -> dict[str, Any]:
        """确定性转换为符合 Adapter-ABI/1.0 五键契约的错误信封字典。"""
        status_val = upstream_status
        if status_val is None and 100 <= self.http_status <= 599:
            status_val = self.http_status
        return {
            "code": self.abi_error_code,
            "message": self.message,
            "retryable": self.retryable,
            "retry_after_ms": retry_after_ms,
            "upstream_status": status_val,
        }

    def to_security_error(self) -> SecurityPolicyError:
        """确定性转换为安全底座异常以便向外输出标准化 MCP 错误载荷。"""
        return SecurityPolicyError(
            self.security_error_code,
            f"[{self.code}] {self.message}",
            node_id=self.node_id,
            retryable=self.retryable,
        )

    def to_mcp_error(self) -> dict[str, Any]:
        """确定性转换为 MCP 标准错误体。"""
        return self.to_security_error().to_mcp_error()


__all__ = [
    "CoreError",
    "CoreErrorCode",
    "MAX_CORE_ERROR_MESSAGE_LENGTH",
    "clean_surrogates_and_nulls",
    "sanitize_core_text",
    "sanitize_core_value",
]
