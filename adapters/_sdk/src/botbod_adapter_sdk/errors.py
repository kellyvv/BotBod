"""BotBod 北向适配器错误码、脱敏异常信封与凭据脱敏工具。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_ERROR_MESSAGE_LENGTH = 512

DEFAULT_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "webhook_secret",
        "signing_secret",
        "client_secret",
        "api_key",
        "apikey",
        "app_secret",
        "encrypt_key",
        "verification_token",
        "authorization",
        "password",
        "passwd",
        "private_key",
        "nonce_token",
        "bot_token",
        "x_api_key",
        "cookie",
        "set_cookie",
    }
)

_AUTH_TOKEN_VALUE_PATTERN = (
    r"(?P<val>"
    r'\\\\\\"(?:[^\s"\\]|\\[^"\\\s])+\\\\\\"'
    r"|\\\\\\'(?:[^\s'\\]|\\[^'\\\s])+\\\\\\'"
    r'|\\"(?:[^\s"\\]|\\\\(?:\\"|\\\\|[^"\\\s])|\\[^"\\\s])+\\"'
    r"|\\'(?:[^\s'\\]|\\\\(?:\\'|\\\\|[^'\\\s])|\\[^'\\\s])+\\'"
    r'|"(?:[^\s"\\]|\\[^\s\r\n])+"'
    r"|'(?:[^\s'\\]|\\[^\s\r\n])+'"
    r"|[A-Za-z0-9._~+/=:-]+"
    r")"
)
_BEARER_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_])(?P<scheme>Bearer|Basic)\s+{_AUTH_TOKEN_VALUE_PATTERN}"
)
_AUTH_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(?P<prefix>authorization\s*(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?\s*Token)\s+"
    + _AUTH_TOKEN_VALUE_PATTERN
)
_WHSEC_RE = re.compile(r"(?<![A-Za-z0-9_])whsec_[A-Za-z0-9+/=_-]{6,}")
_SLACK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])xox[bpar]-[A-Za-z0-9-]{6,}")
_SLACK_APP_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])xapp-[A-Za-z0-9-]{6,}")
_PREFIX_SECRET_RE = re.compile(r"(?<![A-Za-z0-9_])(?:sk|pat)_[A-Za-z0-9_-]{8,}")
_KV_KEY_PATTERN = "|".join(
    re.escape(k).replace("_", "[-_]")
    for k in sorted(DEFAULT_SENSITIVE_KEYS, key=len, reverse=True)
)
_KV_SECRET_RE = re.compile(
    rf"(?i)(?:(?P<kq>\\?\"|\\?')|(?<![A-Za-z0-9_]))"
    rf"(?P<key>{_KV_KEY_PATTERN})"
    rf"(?(kq)(?P=kq)|(?![A-Za-z0-9_]))"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<val>"
    r'\\"(?:[^"\\]|\\\\(?:\\"|\\\\|[^"\\])|\\[^"\\])*\\"'
    r"|\\'(?:[^'\\]|\\\\(?:\\'|\\\\|[^'\\])|\\[^'\\])*\\'"
    r'|"(?:[^"\\]|\\.)*"'
    r"|'(?:[^'\\]|\\.)*'"
    r"|[^\s,;\"'&\\]+"
    r")"
)
_QUOTED_COOKIE_HEADER_RE = re.compile(
    r"(?i)"
    r'(?:(?<!\\)"[ \t]*(?P<hdr_dq>(?:set[-_])?cookie[ \t]*:[ \t]*)'
    r'(?:[^"\\\r\n]|\\.)*(?="|\r|\n|$))'
    r"|(?:(?<!\\)'[ \t]*(?P<hdr_sq>(?:set[-_])?cookie[ \t]*:[ \t]*)"
    r"(?:[^'\\\r\n]|\\.)*(?='|\r|\n|$))"
    r'|(?:\\"[ \t]*(?P<hdr_edq>(?:set[-_])?cookie[ \t]*:[ \t]*)'
    r'(?:[^"\\\r\n]|\\\\(?:\\"|\\\\|[^"\\])|\\[^"\\\r\n])*(?=\\"|\r|\n|$))'
    r"|(?:\\'[ \t]*(?P<hdr_esq>(?:set[-_])?cookie[ \t]*:[ \t]*)"
    r"(?:[^'\\\r\n]|\\\\(?:\\'|\\\\|[^'\\])|\\[^'\\\r\n])*(?=\\'|\r|\n|$))"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_\"'\\-])(?P<uhdr>(?:set[-_])?cookie[ \t]*:[ \t]*)[^\r\n]+"
)
_URL_RE = re.compile(r"(?i)(?:https?|wss?)://[^\s<>\"']+")


class AdapterErrorCode(StrEnum):
    """严格对齐 spec/adapter-abi/v1/errors.schema.json 的 13 项标准错误码。"""

    AUTH_INVALID = "AUTH_INVALID"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    INVALID_TURN_CONTEXT = "INVALID_TURN_CONTEXT"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    BRIDGE_DISCONNECTED = "BRIDGE_DISCONNECTED"
    PROTOCOL_ERROR = "PROTOCOL_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


RETRYABLE_ERROR_CODES: frozenset[AdapterErrorCode] = frozenset(
    {
        AdapterErrorCode.RATE_LIMITED,
        AdapterErrorCode.UPSTREAM_TIMEOUT,
        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
        AdapterErrorCode.BRIDGE_DISCONNECTED,
    }
)


def mask_secret(value: str, *, keep_prefix: int = 0, keep_suffix: int = 0) -> str:
    """将敏感凭据字符串脱敏为掩码。"""
    if not value:
        return "***"
    if keep_prefix < 0 or keep_suffix < 0:
        raise ValueError("keep_prefix 与 keep_suffix 不能为负数")
    if keep_prefix + keep_suffix >= len(value) or (keep_prefix == 0 and keep_suffix == 0):
        return "***"
    prefix = value[:keep_prefix] if keep_prefix else ""
    suffix = value[-keep_suffix:] if keep_suffix else ""
    return f"{prefix}***{suffix}"


def _redact_url_query(url_text: str) -> str:
    """脱敏 URL 查询参数及用户信息中的敏感凭据。"""
    try:
        parts = urlsplit(url_text)
    except ValueError:
        return re.sub(
            r"^((?:https?|wss?)://)([^/@\s]+)@",
            r"\1***@",
            url_text,
            flags=re.IGNORECASE,
        )

    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        netloc = f"***@{host_part}"
        changed = True

    query = parts.query
    query_changed = False
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        redacted_pairs: list[tuple[str, str]] = []
        for k, v in pairs:
            norm_key = k.lower().replace("-", "_")
            if norm_key in DEFAULT_SENSITIVE_KEYS:
                redacted_pairs.append((k, "***"))
                query_changed = True
                changed = True
            else:
                redacted_pairs.append((k, v))
        if query_changed:
            query = urlencode(redacted_pairs)

    if not changed:
        return url_text
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _strip_trailing_context(
    text: str, *, strip_punctuation: bool = False
) -> tuple[str, str]:
    """线性时间剥离尾部外围上下文标点与不平衡右括号。"""
    counts = {
        "(": 0,
        ")": 0,
        "[": 0,
        "]": 0,
        "{": 0,
        "}": 0,
    }
    for ch in text:
        if ch in counts:
            counts[ch] += 1

    end = len(text)
    puncts = {",", ";", ".", "!", "?", "\\"} if strip_punctuation else ()
    while end > 0:
        last = text[end - 1]
        if last in puncts:
            end -= 1
        elif last == ")" and counts[")"] > counts["("]:
            counts[")"] -= 1
            end -= 1
        elif last == "]" and counts["]"] > counts["["]:
            counts["]"] -= 1
            end -= 1
        elif last == "}" and counts["}"] > counts["{"]:
            counts["}"] -= 1
            end -= 1
        else:
            break
    return text[:end], text[end:]


def _redact_url_match(url_text: str) -> str:
    """剥离 URL 尾部外围上下文标点后执行凭据脱敏，并还原尾部标点。"""
    core_url, trailing = _strip_trailing_context(url_text, strip_punctuation=True)
    return f"{_redact_url_query(core_url)}{trailing}"


def _replace_quoted_cookie(match: re.Match[str]) -> str:
    if (hdr := match.group("hdr_dq")) is not None:
        return f'"{hdr}***'
    if (hdr := match.group("hdr_sq")) is not None:
        return f"'{hdr}***"
    if (hdr := match.group("hdr_edq")) is not None:
        return f'\\"{hdr}***'
    hdr = match.group("hdr_esq")
    return f"\\'{hdr}***"


def _mask_wrapped_token(raw_val: str) -> str:
    """保留认证令牌外围引号或多重转义引号，并将内部令牌脱敏为 ***。"""
    for quote in ('\\\\\\"', "\\\\\\'", '\\"', "\\'", '"', "'"):
        if raw_val.startswith(quote) and raw_val.endswith(quote) and len(raw_val) > 2 * len(quote):
            return f"{quote}***{quote}"
    return "***"


_REDACTED_SUFFIX_RE = re.compile(
    r'^[ \t]*(?:$|[\r\n,;}\])]|(?:\\\\\\"|\\\\\\\'|\\"|\\\'|"|\')?\*\*\*)'
)
_BARE_AUTH_SCHEMES = frozenset({"bearer", "basic", "token"})
_REDACTED_AUTH_VALUES = frozenset(
    {
        "bearer ***",
        "basic ***",
        "token ***",
        'bearer "***"',
        "bearer '***'",
        'bearer \\"***\\"',
        "bearer \\'***\\'",
        'bearer \\\\\\"***\\\\\\"',
        "bearer \\\\\\'***\\\\\\'",
        'basic "***"',
        "basic '***'",
        'basic \\"***\\"',
        "basic \\'***\\'",
        'basic \\\\\\"***\\\\\\"',
        "basic \\\\\\'***\\\\\\'",
        'token "***"',
        "token '***'",
        'token \\"***\\"',
        "token \\'***\\'",
        'token \\\\\\"***\\\\\\"',
        "token \\\\\\'***\\\\\\'",
    }
)


def _replace_kv_match(match: re.Match[str]) -> str:
    kq = match.group("kq") or ""
    key_name = match.group("key")
    sep = match.group("sep")
    raw_val = match.group("val")
    key_expr = f"{kq}{key_name}{kq}"

    if raw_val.startswith('\\"') and raw_val.endswith('\\"'):
        unquoted = raw_val[2:-2]
        masked_val = '\\"***\\"'
    elif raw_val.startswith("\\'") and raw_val.endswith("\\'"):
        unquoted = raw_val[2:-2]
        masked_val = "\\'***\\'"
    elif raw_val.startswith('"') and raw_val.endswith('"'):
        unquoted = raw_val[1:-1]
        masked_val = '"***"'
    elif raw_val.startswith("'") and raw_val.endswith("'"):
        unquoted = raw_val[1:-1]
        masked_val = "'***'"
    else:
        core_val, trailing = _strip_trailing_context(raw_val, strip_punctuation=False)
        unquoted = core_val
        masked_val = f"***{trailing}"

    if key_name.lower() == "authorization":
        low_unquoted = unquoted.lower()
        if low_unquoted in _REDACTED_AUTH_VALUES:
            return match.group(0)
        if low_unquoted in _BARE_AUTH_SCHEMES and _REDACTED_SUFFIX_RE.match(
            match.string[match.end() :]
        ):
            return match.group(0)
    return f"{key_expr}{sep}{masked_val}"


def redact_text(text: str) -> str:
    """对任意文本中的常见令牌、密钥前缀与敏感键值进行脱敏过滤。"""
    if not text:
        return text

    sanitized = _URL_RE.sub(lambda m: _redact_url_match(m.group(0)), text)
    sanitized = _BEARER_RE.sub(
        lambda m: f"{m.group('scheme')} {_mask_wrapped_token(m.group('val'))}",
        sanitized,
    )
    sanitized = _AUTH_TOKEN_RE.sub(
        lambda m: f"{m.group('prefix')} {_mask_wrapped_token(m.group('val'))}",
        sanitized,
    )
    sanitized = _WHSEC_RE.sub("whsec_***", sanitized)
    sanitized = _SLACK_TOKEN_RE.sub("xox*-***", sanitized)
    sanitized = _SLACK_APP_TOKEN_RE.sub("xapp-***", sanitized)
    sanitized = _PREFIX_SECRET_RE.sub("***", sanitized)
    sanitized = _QUOTED_COOKIE_HEADER_RE.sub(_replace_quoted_cookie, sanitized)
    sanitized = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group('uhdr')}***", sanitized)
    sanitized = _KV_SECRET_RE.sub(_replace_kv_match, sanitized)
    return sanitized


def _redact_value(value: Any, sensitive_keys: frozenset[str]) -> Any:
    if isinstance(value, Mapping):
        return _redact_mapping_inner(value, sensitive_keys)
    if isinstance(value, list):
        return [_redact_value(item, sensitive_keys) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, sensitive_keys) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value


def _redact_mapping_inner(
    data: Mapping[str, Any],
    sensitive_keys: frozenset[str],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for raw_key, val in data.items():
        key_str = str(raw_key)
        norm_key = key_str.lower().replace("-", "_")
        if norm_key in sensitive_keys:
            if isinstance(val, Mapping):
                result[key_str] = _redact_mapping_inner(val, sensitive_keys)
            elif isinstance(val, str):
                result[key_str] = mask_secret(val)
            else:
                result[key_str] = "***"
        else:
            result[key_str] = _redact_value(val, sensitive_keys)
    return result


def redact_mapping(
    data: Mapping[str, Any],
    *,
    extra_sensitive_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """递归脱敏字典结构中的敏感字段与内嵌令牌文本。"""
    normalized_extra = frozenset(k.lower().replace("-", "_") for k in extra_sensitive_keys)
    sensitive_keys = DEFAULT_SENSITIVE_KEYS | normalized_extra
    return _redact_mapping_inner(data, sensitive_keys)


def _sanitize_error_message(raw_message: Any) -> str:
    """对异常消息执行脱敏、非空兜底与 512 字符长度截断。"""
    text = redact_text(str(raw_message) if raw_message is not None else "").strip()
    if not text:
        return "adapter error"
    if len(text) > MAX_ERROR_MESSAGE_LENGTH:
        return f"{text[: MAX_ERROR_MESSAGE_LENGTH - 3]}..."
    return text


class ErrorEnvelope(BaseModel):
    """对应 spec/adapter-abi/v1/errors.schema.json 的标准异常信封。"""

    model_config = ConfigDict(extra="forbid")

    code: AdapterErrorCode
    message: str = Field(min_length=1, max_length=MAX_ERROR_MESSAGE_LENGTH)
    retryable: bool
    retry_after_ms: int | None = Field(default=None, ge=0)
    upstream_status: int | None = Field(default=None, ge=100, le=599)

    @field_validator("message", mode="before")
    @classmethod
    def _validate_and_sanitize_message(cls, value: Any) -> str:
        return _sanitize_error_message(value)

    @field_validator("retry_after_ms", "upstream_status", mode="before")
    @classmethod
    def _reject_bool_int(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("整数字段不接受布尔值")
        return value

    def to_abi_dict(self) -> dict[str, Any]:
        """导出严格符合 errors.schema.json 的字典（保留全部 5 个必填键含 null）。"""
        return {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
            "retry_after_ms": self.retry_after_ms,
            "upstream_status": self.upstream_status,
        }


class AdapterError(Exception):
    """北向适配器统一跨边界异常，自动脱敏并可序列化为 ErrorEnvelope。"""

    def __init__(
        self,
        code: AdapterErrorCode | str,
        message: str,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        upstream_status: int | None = None,
        http_status: int | None = None,
        cause: BaseException | None = None,
    ) -> None:
        self.code = code if isinstance(code, AdapterErrorCode) else AdapterErrorCode(code)
        self.message = _sanitize_error_message(message)
        self.retryable = (
            bool(retryable) if retryable is not None else (self.code in RETRYABLE_ERROR_CODES)
        )
        if retry_after_ms is not None:
            if isinstance(retry_after_ms, bool) or not isinstance(retry_after_ms, int):
                raise ValueError("retry_after_ms 必须为非负整数或 None")
            if retry_after_ms < 0:
                raise ValueError("retry_after_ms 不能小于 0")
        if upstream_status is not None:
            if isinstance(upstream_status, bool) or not isinstance(upstream_status, int):
                raise ValueError("upstream_status 必须为 100..599 整数或 None")
            if not (100 <= upstream_status <= 599):
                raise ValueError("upstream_status 必须在 100..599 范围内")
        self.retry_after_ms = retry_after_ms
        self.upstream_status = upstream_status
        self.http_status = http_status
        self.cause = cause
        super().__init__(f"[{self.code}] {self.message}")

    def to_envelope(self) -> ErrorEnvelope:
        """转换为标准 ErrorEnvelope 模型实例。"""
        return ErrorEnvelope(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            retry_after_ms=self.retry_after_ms,
            upstream_status=self.upstream_status,
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为严格对齐 errors.schema.json 的字典。"""
        return self.to_envelope().to_abi_dict()


__all__ = [
    "AdapterError",
    "AdapterErrorCode",
    "DEFAULT_SENSITIVE_KEYS",
    "ErrorEnvelope",
    "MAX_ERROR_MESSAGE_LENGTH",
    "RETRYABLE_ERROR_CODES",
    "mask_secret",
    "redact_mapping",
    "redact_text",
]
