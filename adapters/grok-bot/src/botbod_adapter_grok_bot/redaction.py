"""xAI Grok Bot 适配器专属二次凭据脱敏与安全异常格式化工具。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

from botbod_adapter_sdk.errors import (
    DEFAULT_SENSITIVE_KEYS,
    MAX_ERROR_MESSAGE_LENGTH,
    AdapterError,
    mask_secret,
    redact_text,
)
from pydantic import ValidationError

# Grok 适配器扩展敏感字段集合（同时用于映射脱敏、URL 查询参数与文本键值匹配）
GROK_SENSITIVE_KEYS: frozenset[str] = DEFAULT_SENSITIVE_KEYS | frozenset(
    {
        "secondary_secret",
        "webhook_secondary_secret",
        "webhook_bearer_token",
        "bearer_token",
        "slack_bot_token",
        "slack_signing_secret",
        "slack_verification_token",
        "xai_key",
        "xai_api_key",
        "grok_api_key",
        "api_secret",
        "access_key",
        "secret_key",
    }
)

# URL 查询参数与片段中常见的凭据参数名（比字典键更宽泛，纳入通用 key/auth/sig 等）
GROK_URL_SENSITIVE_PARAMS: frozenset[str] = GROK_SENSITIVE_KEYS | frozenset(
    {
        "key",
        "auth",
        "sig",
        "signature",
    }
)

# 文本键值对脱敏键集合
_TEXT_KV_SENSITIVE_KEYS: frozenset[str] = GROK_SENSITIVE_KEYS | frozenset({"key"})

# 1. xAI 官方密钥前缀（如 xai-...）
_XAI_KEY_RE = re.compile(r"(?<![A-Za-z0-9_])xai-[A-Za-z0-9_-]{6,}")

# 2. 完整 URL 匹配（用于拆解并脱敏任意敏感查询参数）
_URL_RE = re.compile(r"(?i)(?:https?|wss?)://[^\s<>\"']+")

# 3. 无协议头或相对路径中的查询参数键值对（如 /cb?key=Secret 或 &secondary_secret=Val）
_QUERY_SENSITIVE_PATTERN = "|".join(
    re.escape(k).replace("_", "[-_]")
    for k in sorted(GROK_URL_SENSITIVE_PARAMS, key=len, reverse=True)
)
_INLINE_QUERY_KV_RE = re.compile(
    rf"(?i)(?P<prefix>[?&](?:{_QUERY_SENSITIVE_PATTERN})=)(?P<val>[^\s&#\"'<>\\]+)"
)

# 4. 适配器扩展敏感键的 JSON / 字典 / 文本键值对匹配（含引号与转义引号）
_EXTRA_KV_KEYS = _TEXT_KV_SENSITIVE_KEYS - DEFAULT_SENSITIVE_KEYS
_EXTRA_KV_KEY_PATTERN = "|".join(
    re.escape(k).replace("_", "[-_]") for k in sorted(_EXTRA_KV_KEYS, key=len, reverse=True)
)
_EXTRA_KV_SECRET_RE = re.compile(
    rf"(?i)(?:(?P<kq>\\?\"|\\?')|(?<![A-Za-z0-9_]))"
    rf"(?P<key>{_EXTRA_KV_KEY_PATTERN})"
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

_CONFIG_SECRET_FIELDS: tuple[str, ...] = (
    "webhook_secret",
    "webhook_bearer_token",
    "bearer_token",
    "secondary_secret",
    "webhook_secondary_secret",
    "api_key",
    "slack_bot_token",
    "slack_signing_secret",
    "slack_verification_token",
)


def _strip_trailing_context(
    text: str, *, strip_punctuation: bool = False
) -> tuple[str, str]:
    """线性剥离尾部外围标点与不平衡右括号。"""
    counts = {"(": 0, ")": 0, "[": 0, "]": 0, "{": 0, "}": 0}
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


def _redact_url_query_params(url_text: str) -> str:
    """对 URL 中的用户信息和全部扩展敏感查询参数执行脱敏，保留明晰的 *** 掩码。"""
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
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        encoded_items: list[str] = []
        query_changed = False
        for k, v in pairs:
            norm_key = k.lower().replace("-", "_")
            safe_k = quote(k, safe="-._~")
            if norm_key in GROK_URL_SENSITIVE_PARAMS:
                encoded_items.append(f"{safe_k}=***")
                query_changed = True
                changed = True
            else:
                # 对非敏感参数值也递归脱敏，防止内嵌 xai- 或 whsec_ 令牌
                redacted_v = _XAI_KEY_RE.sub("xai-***", redact_text(v))
                if redacted_v != v:
                    query_changed = True
                    changed = True
                safe_v = "***" if redacted_v == "***" else quote(redacted_v, safe="-._~*")
                encoded_items.append(f"{safe_k}={safe_v}")
        if query_changed:
            query = "&".join(encoded_items)

    if not changed:
        return url_text
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _redact_url_match(url_text: str) -> str:
    core_url, trailing = _strip_trailing_context(url_text, strip_punctuation=True)
    return f"{_redact_url_query_params(core_url)}{trailing}"


def _replace_extra_kv_match(match: re.Match[str]) -> str:
    kq = match.group("kq") or ""
    key_name = match.group("key")
    sep = match.group("sep")
    raw_val = match.group("val")
    key_expr = f"{kq}{key_name}{kq}"

    if raw_val.startswith('\\"') and raw_val.endswith('\\"'):
        masked_val = '\\"***\\"'
    elif raw_val.startswith("\\'") and raw_val.endswith("\\'"):
        masked_val = "\\'***\\'"
    elif raw_val.startswith('"') and raw_val.endswith('"'):
        masked_val = '"***"'
    elif raw_val.startswith("'") and raw_val.endswith("'"):
        masked_val = "'***'"
    else:
        _, trailing = _strip_trailing_context(raw_val, strip_punctuation=False)
        masked_val = f"***{trailing}"
    return f"{key_expr}{sep}{masked_val}"


def _collect_literal_replacements(config: Any) -> list[tuple[str, str]]:
    """从配置对象或映射中提取非空明文敏感值及其对应脱敏占位符，按长度降序排列。"""
    if config is None:
        return []

    raw_values: list[str] = []
    if isinstance(config, Mapping):
        for field_name in _CONFIG_SECRET_FIELDS:
            val = config.get(field_name)
            if isinstance(val, str) and val.strip():
                raw_values.append(val.strip())
    else:
        for field_name in _CONFIG_SECRET_FIELDS:
            val = getattr(config, field_name, None)
            if isinstance(val, str) and val.strip():
                raw_values.append(val.strip())

    replacements: dict[str, str] = {}
    for secret in raw_values:
        if len(secret) < 6 or set(secret) == {"*"}:
            continue
        if secret.startswith("whsec_"):
            replacements[secret] = "whsec_***"
            body = secret[6:]
            if len(body) >= 6 and set(body) != {"*"}:
                replacements.setdefault(body, "***")
        elif secret.startswith("xai-"):
            replacements[secret] = "xai-***"
        elif secret.startswith("xox"):
            replacements[secret] = "xox*-***"
        else:
            replacements[secret] = "***"

        # 覆盖 URL 编码形态的字面量（如含 + / = 的 Base64 密钥）
        encoded = quote(secret, safe="")
        if encoded != secret and len(encoded) >= 6:
            replacements.setdefault(encoded, "***")

    return sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)


def redact_grok_text(
    text: str,
    config: Any = None,
    *,
    max_length: int | None = None,
) -> str:
    """执行 Grok 适配器全链路二次脱敏，并在指定时截断至最大安全长度。"""
    if not text:
        return ""

    # 1. 对已知敏感 URL 查询参数与基础令牌前缀进行首轮脱敏
    sanitized = _URL_RE.sub(lambda m: _redact_url_match(m.group(0)), str(text))
    sanitized = redact_text(sanitized)

    # 2. 额外脱敏 xai- 前缀、残余内联查询参数以及适配器扩展敏感键
    sanitized = _XAI_KEY_RE.sub("xai-***", sanitized)
    sanitized = _INLINE_QUERY_KV_RE.sub(r"\g<prefix>***", sanitized)
    sanitized = _EXTRA_KV_SECRET_RE.sub(_replace_extra_kv_match, sanitized)

    # 3. 依据传入配置做精准字面量替换（含 whsec_ 完整串及去前缀主体）
    for literal, placeholder in _collect_literal_replacements(config):
        if literal in sanitized:
            sanitized = sanitized.replace(literal, placeholder)

    if max_length is not None and max_length > 0 and len(sanitized) > max_length:
        if max_length <= 3:
            return sanitized[:max_length]
        return f"{sanitized[: max_length - 3]}..."
    return sanitized


def _redact_grok_value(value: Any, sensitive_keys: frozenset[str], config: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact_grok_mapping_inner(value, sensitive_keys, config)
    if isinstance(value, list):
        return [_redact_grok_value(item, sensitive_keys, config) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_grok_value(item, sensitive_keys, config) for item in value)
    if isinstance(value, str):
        return redact_grok_text(value, config=config)
    return value


def _redact_grok_mapping_inner(
    data: Mapping[str, Any],
    sensitive_keys: frozenset[str],
    config: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for raw_key, val in data.items():
        key_str = str(raw_key)
        norm_key = key_str.lower().replace("-", "_")
        if norm_key in sensitive_keys:
            if isinstance(val, Mapping):
                result[key_str] = _redact_grok_mapping_inner(val, sensitive_keys, config)
            elif isinstance(val, str):
                result[key_str] = mask_secret(val)
            else:
                result[key_str] = "***"
        else:
            result[key_str] = _redact_grok_value(val, sensitive_keys, config)
    return result


def redact_grok_mapping(
    data: Mapping[str, Any],
    config: Any = None,
    *,
    extra_sensitive_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """递归脱敏配置或载荷字典，覆盖所有 Grok 敏感字段及内嵌 URL 查询参数。"""
    normalized_extra = frozenset(k.lower().replace("-", "_") for k in extra_sensitive_keys)
    sensitive_keys = GROK_SENSITIVE_KEYS | normalized_extra
    return _redact_grok_mapping_inner(data, sensitive_keys, config)


def format_validation_error(
    exc: ValidationError,
    *,
    config: Any = None,
    max_length: int = MAX_ERROR_MESSAGE_LENGTH,
) -> str:
    """剥离 Pydantic 校验异常中的原始 input_value，仅保留脱敏后的字段路径与原因。"""
    items: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        loc_parts = [str(part) for part in err.get("loc", ())]
        loc_text = ".".join(loc_parts) if loc_parts else "root"
        msg_text = redact_grok_text(str(err.get("msg") or "invalid value"), config=config)
        items.append(f"{loc_text}: {msg_text}")
    summary = "；".join(items) if items else redact_grok_text(str(exc), config=config)
    return redact_grok_text(summary, config=config, max_length=max_length)


def sanitize_grok_error_message(
    raw_message: Any,
    *,
    config: Any = None,
    fallback: str = "adapter error",
) -> str:
    """生成经过二次脱敏与 512 字符上限规范化的安全错误消息。"""
    text = redact_grok_text(
        str(raw_message) if raw_message is not None else "",
        config=config,
    ).strip()
    if not text:
        return fallback
    if len(text) > MAX_ERROR_MESSAGE_LENGTH:
        return f"{text[: MAX_ERROR_MESSAGE_LENGTH - 3]}..."
    return text


def sanitize_adapter_error(err: AdapterError, *, config: Any = None) -> AdapterError:
    """确保任何对外抛出或推流的 AdapterError 及其子类均经过适配器级二次脱敏。"""
    cleaned = sanitize_grok_error_message(err.message, config=config)
    if cleaned == err.message:
        return err
    if type(err) is not AdapterError:
        err.message = cleaned
        err.args = (f"[{err.code}] {cleaned}",)
        return err
    return AdapterError(
        err.code,
        cleaned,
        retryable=err.retryable,
        retry_after_ms=err.retry_after_ms,
        upstream_status=err.upstream_status,
        http_status=err.http_status,
        cause=err.cause,
    )


__all__ = [
    "GROK_SENSITIVE_KEYS",
    "GROK_URL_SENSITIVE_PARAMS",
    "format_validation_error",
    "redact_grok_mapping",
    "redact_grok_text",
    "sanitize_adapter_error",
    "sanitize_grok_error_message",
]
