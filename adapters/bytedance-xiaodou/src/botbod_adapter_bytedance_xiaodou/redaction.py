"""字节小豆扩展凭据脱敏与安全日志过滤工具。"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from ._sdk_compat import (
    DEFAULT_SENSITIVE_KEYS,
    AdapterError,
    AdapterErrorCode,
    mask_secret,
    redact_mapping,
    redact_text,
)

XIAODOU_EXTRA_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "tenant_access_token",
        "app_access_token",
        "appsecret",
        "accesstoken",
        "refreshtoken",
        "x_acs_dingtalk_access_token",
        "app_key",
        "appkey",
        "corp_secret",
        "corpsecret",
        "robot_secret",
        "robotsecret",
        "suite_secret",
        "suitesecret",
        "signingsecret",
        "verificationtoken",
        "encryptkey",
        "clientsecret",
        "x_lark_signature",
        "sign",
    }
)

XIAODOU_SENSITIVE_KEYS: frozenset[str] = DEFAULT_SENSITIVE_KEYS | XIAODOU_EXTRA_SENSITIVE_KEYS

_EXTRA_KEY_PATTERN = "|".join(
    re.escape(k).replace("_", "[-_]?")
    for k in sorted(XIAODOU_EXTRA_SENSITIVE_KEYS, key=len, reverse=True)
)
_XIAODOU_KV_RE = re.compile(
    rf"(?i)(?:(?P<kq>\\?\"|\\?')|(?<![A-Za-z0-9_]))"
    rf"(?P<key>{_EXTRA_KEY_PATTERN})"
    rf"(?(kq)(?P=kq)|(?![A-Za-z0-9_]))"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<val>"
    r'\\"(?:[^"\\]|\\.)*\\"'
    r"|\\'(?:[^'\\]|\\.)*\\'"
    r'|"(?:[^"\\]|\\.)*"'
    r"|'(?:[^'\\]|\\.)*'"
    r"|[^\s,;\"'&\\]+"
    r")"
)
_XIAODOU_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:t-[A-Za-z0-9._-]{8,}|cli_[A-Za-z0-9_-]{8,})"
)


def _replace_extra_kv(match: re.Match[str]) -> str:
    kq = match.group("kq") or ""
    key = match.group("key")
    sep = match.group("sep")
    raw_val = match.group("val")
    if raw_val.startswith('"') and raw_val.endswith('"'):
        masked = '"***"'
    elif raw_val.startswith("'") and raw_val.endswith("'"):
        masked = "'***'"
    elif raw_val.startswith('\\"') and raw_val.endswith('\\"'):
        masked = '\\"***\\"'
    elif raw_val.startswith("\\'") and raw_val.endswith("\\'"):
        masked = "\\'***\\'"
    else:
        masked = "***"
    return f"{kq}{key}{kq}{sep}{masked}"


def redact_xiaodou_text(
    text: str,
    *,
    extra_secrets: Iterable[str] = (),
) -> str:
    """对文本执行已知密钥实例掩码、扩展键值正则脱敏与 SDK 基础脱敏。"""
    if not text:
        return text

    sanitized = text
    # 按长度倒序替换已知明文凭据实例，防止短密钥子串干扰长密钥替换
    unique_secrets = sorted(
        {s for s in extra_secrets if isinstance(s, str) and len(s) >= 4},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        if secret in sanitized:
            sanitized = sanitized.replace(secret, "***")

    sanitized = _XIAODOU_KV_RE.sub(_replace_extra_kv, sanitized)
    sanitized = _XIAODOU_TOKEN_PREFIX_RE.sub("***", sanitized)
    sanitized = redact_text(sanitized)
    return sanitized


def _redact_nested_strings(value: Any, extra_secrets: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _redact_nested_strings(v, extra_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_nested_strings(item, extra_secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_nested_strings(item, extra_secrets) for item in value)
    if isinstance(value, str):
        return redact_xiaodou_text(value, extra_secrets=extra_secrets)
    return value


def redact_xiaodou_mapping(
    data: Mapping[str, Any],
    *,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """递归脱敏嵌套字典中的飞书、钉钉与通用敏感字段。"""
    secret_tuple = tuple(s for s in extra_secrets if isinstance(s, str) and len(s) >= 4)
    base_redacted = redact_mapping(data, extra_sensitive_keys=XIAODOU_SENSITIVE_KEYS)
    result = _redact_nested_strings(base_redacted, secret_tuple)
    assert isinstance(result, dict)
    return result


def build_sanitized_error(
    code: AdapterErrorCode,
    message: str,
    *,
    extra_secrets: Iterable[str] = (),
    retryable: bool | None = None,
    retry_after_ms: int | None = None,
    upstream_status: int | None = None,
    http_status: int | None = None,
    cause: BaseException | None = None,
) -> AdapterError:
    """构建经全量凭据掩码过滤的标准化 AdapterError（绝不挂载未脱敏底层异常）。"""
    secret_tuple = tuple(s for s in extra_secrets if isinstance(s, str) and len(s) >= 4)
    safe_message = redact_xiaodou_text(message, extra_secrets=secret_tuple)
    safe_cause: RuntimeError | None = None
    if cause is not None:
        safe_cause_msg = redact_xiaodou_text(str(cause), extra_secrets=secret_tuple)
        safe_cause = RuntimeError(safe_cause_msg)
        safe_cause.__cause__ = None
        safe_cause.__context__ = None
        safe_cause.__suppress_context__ = True

    return AdapterError(
        code,
        safe_message,
        retryable=retryable,
        retry_after_ms=retry_after_ms,
        upstream_status=upstream_status,
        http_status=http_status,
        cause=safe_cause,
    )


class XiaodouRedactingFilter(logging.Filter):
    """日志过滤器：自动掩码小豆适配器日志中的已知密钥与平台令牌。"""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: set[str] = {
            s for s in extra_secrets if isinstance(s, str) and len(s) >= 4
        }

    def add_secret(self, secret: str | None) -> None:
        """动态登记新获得的临时访问令牌，确保后续日志绝对不可输出其原文。"""
        if isinstance(secret, str) and len(secret) >= 4:
            self._secrets.add(secret)

    def add_secrets(self, secrets: Iterable[str]) -> None:
        """批量补充已知凭据字符串。"""
        for secret in secrets:
            self.add_secret(secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_xiaodou_text(rendered, extra_secrets=self._secrets)
        record.args = ()
        return True


_PACKAGE_LOGGER_NAME = "botbod_adapter_bytedance_xiaodou"
_MANAGED_LOGGER_NAMES: tuple[str, ...] = (
    _PACKAGE_LOGGER_NAME,
    f"{_PACKAGE_LOGGER_NAME}.adapter",
    f"{_PACKAGE_LOGGER_NAME}.feishu",
    f"{_PACKAGE_LOGGER_NAME}.dingtalk",
    f"{_PACKAGE_LOGGER_NAME}.transport",
    f"{_PACKAGE_LOGGER_NAME}.config",
    f"{_PACKAGE_LOGGER_NAME}.models",
    f"{_PACKAGE_LOGGER_NAME}.redaction",
)
_SHARED_LOG_FILTER = XiaodouRedactingFilter()


def install_xiaodou_log_filter(extra_secrets: Iterable[str] = ()) -> XiaodouRedactingFilter:
    """将共享脱敏过滤器防重复挂载至包顶层及各子模块日志器，并同步敏感凭据。"""
    _SHARED_LOG_FILTER.add_secrets(extra_secrets)
    for logger_name in _MANAGED_LOGGER_NAMES:
        target_logger = logging.getLogger(logger_name)
        if not any(isinstance(flt, XiaodouRedactingFilter) for flt in target_logger.filters):
            target_logger.addFilter(_SHARED_LOG_FILTER)
        else:
            for flt in target_logger.filters:
                if isinstance(flt, XiaodouRedactingFilter) and flt is not _SHARED_LOG_FILTER:
                    flt.add_secrets(extra_secrets)
    return _SHARED_LOG_FILTER


def register_xiaodou_log_secret(secret: str | None) -> None:
    """将运行时获取或刷新的访问令牌同步登记到全包日志脱敏过滤器中。"""
    if not isinstance(secret, str) or len(secret) < 4:
        return
    _SHARED_LOG_FILTER.add_secret(secret)
    for logger_name in _MANAGED_LOGGER_NAMES:
        target_logger = logging.getLogger(logger_name)
        for flt in target_logger.filters:
            if isinstance(flt, XiaodouRedactingFilter):
                flt.add_secret(secret)


__all__ = [
    "XIAODOU_EXTRA_SENSITIVE_KEYS",
    "XIAODOU_SENSITIVE_KEYS",
    "XiaodouRedactingFilter",
    "build_sanitized_error",
    "install_xiaodou_log_filter",
    "mask_secret",
    "redact_xiaodou_mapping",
    "redact_xiaodou_text",
    "register_xiaodou_log_secret",
]
