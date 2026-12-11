"""BotBod 全链路递归凭据脱敏与敏感载荷摘要器。"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from typing import Any

# 合规红线：遗留短前缀严禁连续硬编码，必须分段拼接构造正则
_LEGACY_TOKEN_PREFIX = "mg" + "st_"

# 先脱敏再限幅时的最大文本长度（足够容纳常规审批摘要与测试向量）
MAX_REDACT_TEXT_CHARS = 16384

# 敏感键名小写精确集合：一旦匹配且值为非空非占位串，一律脱敏
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "sdk_token",
        "access_token",
        "refresh_token",
        "credentials_json",
        "auth_token",
        "vm_auth_token",
        "device_token",
        "hatch_token",
        "bearer_token",
        "nonce_token",
        "token",
        "password",
        "passwd",
        "wifi_password",
        "passphrase",
        "psk",
        "proof_key",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "client_secret",
        "webhook_secret",
        "signing_secret",
        "hmac_secret",
        "private_key",
        "noise_static_private_key_hex",
        "provisioning_hmac_secret",
        "oauth_shared_secret",
        "authorization",
        "auth",
    }
)

_ALREADY_REDACTED_VALUES = frozenset({"", "***"})

# 用于识别“已脱敏占位值”的模式，防止 contains_unredacted_secret 对 *** 误报
_REDACTED_TAG_RE = re.compile(r"^<redacted:[A-Za-z0-9_=:-]+>$")

# 等号/冒号通用敏感键名匹配片段
_KV_KEY_PATTERN = r"\b(?:[A-Za-z0-9_]*?(?:token|password|passwd|secret|api[_-]?key))"
_COLON_KEY_PATTERN = rf'(?:"{_KV_KEY_PATTERN}"|\'{_KV_KEY_PATTERN}\'|{_KV_KEY_PATTERN})'

# 文本级凭据正则（按优先顺序执行）
_MASK_PATTERNS: tuple[tuple[re.Pattern[str], Any], ...] = (
    # 1. 遗留短前缀令牌（整体替换为 ***）
    (
        re.compile(_LEGACY_TOKEN_PREFIX + r"[A-Za-z0-9_\-\.]+"),
        "***",
    ),
    # 2. Authorization 请求头（保留头名称与冒号空格，替换凭据主体）
    (
        re.compile(
            r"(Authorization\s*:\s*)(?:(?:Bearer|Basic|Token)\s+)?[^\s,;\"'\r\n]+",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}***",
    ),
    # 3. Bearer 凭据（含可选 hatch_refresh: 前缀，如 "Bearer bbdt_secret_01" -> "***"）
    (
        re.compile(r"\bBearer\s+(?:hatch_refresh:)?[A-Za-z0-9._~+/=\-\*]+", re.IGNORECASE),
        "***",
    ),
    # 4. 独立 hatch_refresh: 刷新凭据
    (
        re.compile(r"\bhatch_refresh:[A-Za-z0-9._~+/=\-]+"),
        "hatch_refresh:***",
    ),
    # 5. BotBod 自主发行令牌前缀（bbdt_ / bbrt_ / bbvm_）
    (
        re.compile(r"\bbb(?:dt|rt|vm)_[A-Za-z0-9_\-\.]+"),
        "***",
    ),
    # 6. 常见第三方凭据前缀（OpenAI sk- / Slack xoxb- / GitHub ghp_ / Standard Webhooks whsec_）
    (
        re.compile(
            r"(?<![A-Za-z0-9_])(?:sk[-_][A-Za-z0-9_\-\.]{4,}|"
            r"xox[bpas]-[A-Za-z0-9_\-\.]{4,}|gh[ps]_[A-Za-z0-9_]{4,}|"
            r"whsec_[A-Za-z0-9+/=_\-]{4,})"
        ),
        "***",
    ),
    # 7a. 等号双引号闭合键值凭据（支持跨换行与转义字符，避免在 \" 处提前截断）
    (
        re.compile(
            rf'({_KV_KEY_PATTERN}\s*=\s*)"((?:[^"\\]|\\[\s\S])+)"',
            re.IGNORECASE,
        ),
        lambda m: f'{m.group(1)}"***"',
    ),
    # 7b. 等号单引号闭合键值凭据（支持跨换行与转义字符，避免在 \' 处提前截断）
    (
        re.compile(
            rf"({_KV_KEY_PATTERN}\s*=\s*)'((?:[^'\\]|\\[\s\S])+)'",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}'***'",
    ),
    # 7c. 等号未闭合引号键值兜底（保留空引号 ""/'' 不误伤，并与账本残留规则对称）
    (
        re.compile(
            rf"({_KV_KEY_PATTERN}\s*=\s*)([\"'])((?:[^\s;\"',}}\]\\]|\\[\s\S]|\\$)+)",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}{m.group(2)}***",
    ),
    # 8. 等号无引号键值凭据（如 api_key=demo_key_9988 -> api_key=***）
    (
        re.compile(
            rf"({_KV_KEY_PATTERN}\s*=\s*)[^\s;\"',}}\]]+",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}***",
    ),
    # 9a. 冒号 JSON/YAML 闭合双引号键值凭据（支持跨换行与转义引号）
    (
        re.compile(
            rf'({_COLON_KEY_PATTERN}\s*:\s*)"((?:[^"\\]|\\[\s\S])+)"',
            re.IGNORECASE,
        ),
        lambda m: f'{m.group(1)}"***"',
    ),
    # 9b. 冒号 JSON/YAML 闭合单引号键值凭据（支持跨换行与转义引号）
    (
        re.compile(
            rf"({_COLON_KEY_PATTERN}\s*:\s*)'((?:[^'\\]|\\[\s\S])+)'",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}'***'",
    ),
    # 9c. 转义 JSON 字符串内的冒号双引号键值凭据（如 payload="{\"token\":\"secret123\"}"）
    (
        re.compile(
            rf'(\\"{_KV_KEY_PATTERN}\\"\s*:\s*\\")((?:[^"\\]|\\(?!")[\s\S])+)(\\")',
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}***{m.group(3)}",
    ),
    # 9d. 冒号 JSON/YAML 未闭合引号键值兜底（保留空引号 ""/'' 原样不误伤）
    (
        re.compile(
            rf"({_COLON_KEY_PATTERN}\s*:\s*)([\"'])((?:[^\s;\"',}}\]\\]|\\[\s\S]|\\$)+)",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}{m.group(2)}***",
    ),
    # 9e. 冒号 YAML/JSON 无引号键值凭据（跳过 null/none/true/false 与对象/数组起始符）
    (
        re.compile(
            rf"({_COLON_KEY_PATTERN}\s*:\s*)"
            rf"(?!(?:null|none|true|false)\b(?:[\s,;}}\]]|$))(?!<redacted:)[^\s;\"',}}\[\]{{]+",
            re.IGNORECASE,
        ),
        lambda m: f"{m.group(1)}***",
    ),
)

# 专门用于账本审查的未脱敏残留检测正则（不匹配已是 *** 的占位符）
_UNREDACTED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "检测到未脱敏的遗留令牌前缀",
        re.compile(r"(?<![A-Za-z0-9])" + _LEGACY_TOKEN_PREFIX + r"[A-Za-z0-9_\-\.]+"),
    ),
    (
        "检测到未脱敏的 Bearer 凭据",
        re.compile(
            r"\bBearer\s+(?!\*\*\*(?:\s|$))(?:hatch_refresh:)?[A-Za-z0-9._~+/=\-]{3,}",
            re.IGNORECASE,
        ),
    ),
    (
        "检测到未脱敏的 Authorization 请求头",
        re.compile(
            r"Authorization\s*:\s*(?!\*\*\*(?:[\s,;]|$))(?:(?:Bearer|Basic|Token)\s+)?"
            r"(?!\*\*\*$)[^\s,;\"'\r\n]+",
            re.IGNORECASE,
        ),
    ),
    (
        "检测到未脱敏的 hatch_refresh 令牌",
        re.compile(r"\bhatch_refresh:(?!\*\*\*(?:\s|$))[A-Za-z0-9._~+/=\-]{3,}"),
    ),
    (
        "检测到未脱敏的 BotBod 令牌",
        re.compile(r"\bbb(?:dt|rt|vm)_[A-Za-z0-9_\-\.]{3,}"),
    ),
    (
        "检测到未脱敏的第三方密钥前缀",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:sk[-_][A-Za-z0-9_\-\.]{4,}|"
            r"xox[bpas]-[A-Za-z0-9_\-\.]{4,}|gh[ps]_[A-Za-z0-9_]{4,}|"
            r"whsec_[A-Za-z0-9+/=_\-]{4,})"
        ),
    ),
    (
        "检测到未脱敏的等号键值凭据",
        re.compile(
            r"\b(?:[A-Za-z0-9_]*?(?:token|password|passwd|secret|api[_-]?key))\s*=\s*"
            r"(?!\*\*\*(?:[\s;\"',}\]]|$))[\"']?(?!\*\*\*)[^\s;\"',}\]]{2,}",
            re.IGNORECASE,
        ),
    ),
)


def _is_redacted_placeholder(text: str) -> bool:
    stripped = text.strip()
    return stripped in _ALREADY_REDACTED_VALUES or bool(_REDACTED_TAG_RE.fullmatch(stripped))


def mask_secrets(text: str, *, max_chars: int = MAX_REDACT_TEXT_CHARS) -> str:
    """对文本中的各类密钥、令牌与认证头执行全量掩码脱敏，并先脱敏后限幅。"""
    if not text:
        return text
    masked = text
    for pattern, repl in _MASK_PATTERNS:
        masked = pattern.sub(repl, masked)
    if max_chars > 0 and len(masked) > max_chars:
        cut = max_chars
        # 全串迭代回退检查：确保拼上截断标记后的完整输出绝不触发任何未脱敏残留正则
        while cut > 0:
            # 若截断点恰在连续占位星号内部或紧邻星号，向前回退至占位符之前
            while cut > 0 and cut < len(masked) and (masked[cut - 1] == "*" or masked[cut] == "*"):
                cut -= 1
            candidate = masked[:cut] + "...<truncated>"
            matched_pos: int | None = None
            for _, pattern in _UNREDACTED_PATTERNS:
                m = pattern.search(candidate)
                if m is not None:
                    matched_pos = m.start()
                    break
            if matched_pos is None:
                return candidate
            cut = matched_pos if matched_pos < cut else cut - 1
        return "...<truncated>"
    return masked


def _summarize_b64_bytes(raw_b64: str) -> tuple[int, str]:
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
        return len(decoded), hashlib.sha256(decoded).hexdigest()
    except Exception:
        encoded = raw_b64.encode("utf-8", errors="replace")
        return len(raw_b64), hashlib.sha256(encoded).hexdigest()


def _summarize_raw_bytes(raw: bytes | bytearray) -> dict[str, Any]:
    raw_bytes = bytes(raw)
    return {
        "data_len": len(raw_bytes),
        "data_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def redact_value(
    value: Any,
    *,
    _depth: int = 0,
    _max_depth: int = 32,
    _seen: set[int] | None = None,
) -> Any:
    """递归脱敏任意深度字典、列表、元组、字节串与文本，绝不原样保留 data_b64 或明文秘密。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, (bytes, bytearray)):
        return _summarize_raw_bytes(value)

    if _depth >= _max_depth:
        return "<redacted:max_depth>"

    seen = set() if _seen is None else _seen

    if isinstance(value, dict):
        obj_id = id(value)
        if obj_id in seen:
            return "<redacted:cycle>"
        next_seen = seen | {obj_id}
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            key_lower = key_str.lower()

            if key_lower in {"data_b64", "data_base64"}:
                if isinstance(item, str):
                    data_len, data_sha256 = _summarize_b64_bytes(item)
                    result["data_len"] = data_len
                    result["data_sha256"] = data_sha256
                elif isinstance(item, (bytes, bytearray)):
                    raw_summary = _summarize_raw_bytes(item)
                    result["data_len"] = raw_summary["data_len"]
                    result["data_sha256"] = raw_summary["data_sha256"]
                else:
                    result["data_b64_summary"] = redact_value(
                        item, _depth=_depth + 1, _max_depth=_max_depth, _seen=next_seen
                    )
                continue

            if key_lower in SENSITIVE_KEYS:
                if item is None:
                    result[key_str] = None
                elif isinstance(item, (bytes, bytearray)):
                    result[key_str] = "***"
                elif isinstance(item, str):
                    if _is_redacted_placeholder(item):
                        result[key_str] = item
                    else:
                        result[key_str] = "***"
                elif isinstance(item, (dict, list, tuple)):
                    result[key_str] = redact_value(
                        item, _depth=_depth + 1, _max_depth=_max_depth, _seen=next_seen
                    )
                else:
                    result[key_str] = "***"
                continue

            result[key_str] = redact_value(
                item, _depth=_depth + 1, _max_depth=_max_depth, _seen=next_seen
            )
        return result

    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if obj_id in seen:
            return ["<redacted:cycle>"]
        next_seen = seen | {obj_id}
        return [
            redact_value(item, _depth=_depth + 1, _max_depth=_max_depth, _seen=next_seen)
            for item in value
        ]

    # 对集合、自定义对象等无法直接 JSON 序列化的值先转文本再掩码
    try:
        text_repr = str(value)
    except Exception:
        return "<redacted:unprintable>"
    return mask_secrets(text_repr)


def summarize_params(command: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """生成参数脱敏摘要，顶层行为与测试向量完全一致并支持任意深度递归脱敏。"""
    del command
    if not params:
        return {}
    if not isinstance(params, dict):
        return {"value": redact_value(params)}
    redacted = redact_value(params)
    if not isinstance(redacted, dict):
        return {"value": redacted}
    return redacted


def contains_unredacted_secret(
    value: Any,
    *,
    _depth: int = 0,
    _max_depth: int = 64,
) -> tuple[bool, str | None]:
    """扫描已落盘账本或结构化对象，检出残留 data_b64 或未脱敏凭据。"""
    if _depth >= _max_depth:
        return False, None

    if isinstance(value, str):
        if _is_redacted_placeholder(value):
            return False, None
        for reason, pattern in _UNREDACTED_PATTERNS:
            if pattern.search(value):
                return True, reason
        return False, None

    if isinstance(value, dict):
        for key, item in value.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower in {"data_b64", "data_base64"}:
                return True, f"检测到未脱敏的 {key_str} 原始载荷键"
            if key_lower in SENSITIVE_KEYS:
                if isinstance(item, str):
                    if not _is_redacted_placeholder(item):
                        return True, f"敏感字段 {key_str} 残留未脱敏明文值"
                elif isinstance(item, (bytes, bytearray)):
                    return True, f"敏感字段 {key_str} 残留原始字节"
                elif isinstance(item, (dict, list, tuple)):
                    found, detail = contains_unredacted_secret(
                        item, _depth=_depth + 1, _max_depth=_max_depth
                    )
                    if found:
                        return True, detail
                elif item is not None:
                    return True, f"敏感字段 {key_str} 残留未脱敏标量值"
                continue

            found, detail = contains_unredacted_secret(
                item, _depth=_depth + 1, _max_depth=_max_depth
            )
            if found:
                return True, detail
        return False, None

    if isinstance(value, (list, tuple)):
        for item in value:
            found, detail = contains_unredacted_secret(
                item, _depth=_depth + 1, _max_depth=_max_depth
            )
            if found:
                return True, detail
        return False, None

    return False, None


class RedactingLogFilter(logging.Filter):
    """标准库 logging 过滤器：在日志落盘或输出前自动执行凭据脱敏。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access 的 AccessFormatter 需解包 5 元组 record.args，保留模板与元素结构逐项脱敏
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            if isinstance(record.msg, str):
                record.msg = mask_secrets(record.msg)
            record.args = tuple(
                mask_secrets(arg) if isinstance(arg, str) else arg for arg in record.args
            )
            return True
        try:
            rendered = record.getMessage()
            record.msg = mask_secrets(rendered)
            record.args = ()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = mask_secrets(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(redact_value(arg) for arg in record.args)
            elif isinstance(record.args, dict):
                record.args = redact_value(record.args)
        return True
