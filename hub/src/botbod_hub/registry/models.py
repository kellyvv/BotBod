"""BotBod 设备能力注册表核心领域模型、字段字节边界校验与脱敏摘要视图。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from botbod_hub.i18n import normalize_lang
from botbod_hub.registry.errors import (
    RegistryErrorCode,
    RegistryValidationError,
)
from botbod_hub.registry.tunnel import (
    TUNNEL_HUB_VIRTUAL_IPV4,
    TunnelLanEndpoint,
    validate_lan_endpoint,
)
from botbod_hub.security.policy import DevicePolicyState
from botbod_hub.security.redaction import (
    SENSITIVE_KEYS,
    contains_unredacted_secret,
    mask_secrets,
    redact_value,
)

MAX_GUIDE_UTF8_BYTES = 4096
MAX_GUIDE_SUMMARY_CHARS = 512
TUNNEL_READY_SUMMARY_BADGE = "[能力: 局域网隧道已就绪]"
_TRUNCATED_MARKER = "...<truncated>"

MODEL_ID_RE = re.compile(r"^[a-z0-9-]{1,64}$")
MODEL_NAME_RE = re.compile(r"^[ !#-\[\]-~]{1,128}$")
DEVICE_FAMILY_RE = re.compile(r"^[a-z0-9-]{1,64}$")
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")

_VALID_SCREEN_SHAPES = frozenset({"none", "round", "rect", "epd"})
_VALID_AUDIO_CODECS = frozenset({"opus", "lc3", "pcm16le", "sbc"})
_VALID_SAMPLE_RATES = frozenset({8000, 16000, 24000, 48000})
_VALID_FRAME_MS = frozenset({10, 20, 40, 60})

_REGISTRY_EXACT_SENSITIVE_KEYS: frozenset[str] = (
    SENSITIVE_KEYS
    | frozenset(
        {
            "secret_token",
            "lan_ipv4",
            "lan_prefix",
            "lan_cidr",
            "network_ssid",
            "wifi_ssid",
            "bssid",
            "ssid",
            "wifi",
            "wlan",
            "ap_ssid",
            "wifi_name",
            "wlan_ssid",
        }
    )
)
_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "credential",
    "private_key",
    "auth",
)
_SENSITIVE_KV_KEY_BODY = (
    r"(?:lan_ipv4|lan_prefix|lan_cidr|lan_ip|subnet|"
    r"network_ssid|wifi_ssid|bssid|ssid|wifi|wlan|ap_ssid|wifi_name|wlan_ssid|"
    r"wifi_password|wifi_pass|passphrase|psk|credential|private_key|authorization|"
    r"access_token|auth_token|refresh_token|device_token|vm_auth_token|sdk_token|"
    r"secret_token|secret_key|client_secret|webhook_secret|signing_secret|"
    r"apikey|api[_-]?key|token|password|passwd|secret|"
    r"[A-Za-z0-9_]*?(?:_token|_secret|_key|_password|_passwd|_ssid))"
)
_SENSITIVE_KV_KEY_PATTERN = (
    rf'(?:"{_SENSITIVE_KV_KEY_BODY}"|\'{_SENSITIVE_KV_KEY_BODY}\'|{_SENSITIVE_KV_KEY_BODY})'
)
# 排除空白、英文常见定界标点、中文全角标点与引号；半角冒号仅在后接令牌内容位时保留，否则作为定界符
_KV_UNQUOTED_CHAR = (
    r"(?:[^\s,;\"'()\[\]{}<>“”‘’《》：，。；、！？（）【】「」:]"
    r"|:(?=[A-Za-z0-9_\-+/=]))"
)
_KV_VALUE_PATTERN = (
    rf'(?:"(?:[^"\\]|\\[\s\S])*"|\'(?:[^\'\\]|\\[\s\S])*\'|'
    rf'["\']{_KV_UNQUOTED_CHAR}+|{_KV_UNQUOTED_CHAR}+)'
)
_SENSITIVE_NET_KV_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?:"
    rf"(?P<auth_key>(?:\"authorization\"|'authorization'|authorization))"
    rf"[ \t]*[:=](?:[ \t]*|\s*(?=[\"']))"
    rf"(?:(?:Bearer|Basic|Token)[ \t]+)?(?P<auth_val>{_KV_VALUE_PATTERN})"
    rf"|(?P<kv_key>{_SENSITIVE_KV_KEY_PATTERN})"
    rf"[ \t]*[:=](?:[ \t]*|\s*(?=[\"']))"
    rf"(?P<kv_val>{_KV_VALUE_PATTERN})"
    rf")",
    re.IGNORECASE,
)
# 中文紧邻无空格安全的令牌前缀脱敏正则（严禁使用 \b）
_SENSITIVE_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?i:Bearer)\s+(?:hatch_refresh:)?[A-Za-z0-9_\-\.~+/=*]+"
    r"|bb(?:dt|rt|vm|sdk)_[A-Za-z0-9_\-\.]+"
    r"|hatch_refresh:[A-Za-z0-9_\-\.~+/=]+"
    r"|sk[-_][A-Za-z0-9_\-]{8,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{8,}"
    r"|whsec_[A-Za-z0-9_\-+/=]{8,}"
    r"|gh[ps]_[A-Za-z0-9_]{8,}"
    r")"
)
_LOCAL_UNREDACTED_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?i:Bearer)\s+(?!\*\*\*(?:[\s,;\"'()\[\]{}<>“”‘’《》：，。；、！？（）【】「」]|$))"
    r"(?:hatch_refresh:)?[A-Za-z0-9_\-\.~+/=]{2,}"
    r"|bb(?:dt|rt|vm|sdk)_[A-Za-z0-9_\-\.]+"
    r"|hatch_refresh:(?!\*\*\*)[A-Za-z0-9_\-\.~+/=]+"
    r"|sk[-_][A-Za-z0-9_\-]{8,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{8,}"
    r"|whsec_[A-Za-z0-9_\-+/=]{8,}"
    r"|gh[ps]_[A-Za-z0-9_]{8,}"
    r")"
)
_PROTECTED_REDACTED_SPAN_RE = re.compile(
    r"\[redacted-(?:ip|ssid)\]"
    r"|(?<![A-Za-z0-9_])(?:\"[A-Za-z0-9_.-]+\"|'[A-Za-z0-9_.-]+'|[A-Za-z0-9_.-]+)"
    r"[ \t]*[:=][ \t]*(?:\*\*\*|\"\*\*\*\"|'\*\*\*')",
    re.IGNORECASE,
)
_IPV4_LITERAL_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?![A-Za-z0-9_.])"
)
_PROTECTED_SUMMARY_SPAN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[redacted-(?:ip|ssid)\]", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])hatch_refresh:\*\*\*"),
    re.compile(r"(?<![A-Za-z0-9_])Bearer\s+\*\*\*", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])bb(?:dt|rt|vm|sdk)_\*\*\*"),
    re.compile(r"(?<![A-Za-z0-9_])Authorization\s*[:=]\s*\*\*\*", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9_])(?:\"[A-Za-z0-9_.-]+\"|'[A-Za-z0-9_.-]+'|[A-Za-z0-9_.-]+)"
        r"\s*[:=]\s*(?:\*\*\*|\"\*\*\*\"|'\*\*\*')"
    ),
    re.compile(r"\*{2,}"),
)


def _ensure_valid_utf8(
    raw: str,
    *,
    code: RegistryErrorCode = RegistryErrorCode.INVALID_CAPABILITIES,
    field: str,
) -> bytes:
    """校验字符串可无损编码为 UTF-8，拦截孤立 UTF-16 代理项并转换为结构化校验异常。"""
    try:
        return raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RegistryValidationError(
            code,
            f"{field} 包含非法 Unicode 代理字符，无法编码为 UTF-8",
            field=field,
        ) from exc


def _validate_nested_utf8(
    value: Any,
    *,
    code: RegistryErrorCode,
    field: str,
    _depth: int = 0,
    _max_depth: int = 32,
) -> None:
    """递归检查嵌套容器中的字符串键与值是否均为合法 UTF-8 文本，并限制最大嵌套深度。"""
    if _depth > _max_depth:
        raise RegistryValidationError(
            code,
            f"{field} 嵌套深度超限（最大允许 {_max_depth} 层）",
            field=field,
        )
    if isinstance(value, str):
        _ensure_valid_utf8(value, code=code, field=field)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                _ensure_valid_utf8(k, code=code, field=field)
            _validate_nested_utf8(
                v, code=code, field=field, _depth=_depth + 1, _max_depth=_max_depth
            )
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_nested_utf8(
                item, code=code, field=field, _depth=_depth + 1, _max_depth=_max_depth
            )


class DeviceProtocol(StrEnum):
    """接入 BotBod 中枢的纯自主南向物理终端协议类型。"""

    BBP_LITE = "bbp_lite"
    BBP_BLE = "bbp_ble"


def _is_sensitive_key(key: str) -> bool:
    lower = key.strip().lower()
    if lower in _REGISTRY_EXACT_SENSITIVE_KEYS:
        return True
    return any(sub in lower for sub in _SENSITIVE_KEY_SUBSTRINGS)


def sanitize_metadata_mapping(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """对扩展元数据执行递归脱敏与敏感键清理，严禁明文密钥或内网隐私落入公开层。"""
    if not raw:
        return {}
    _validate_nested_utf8(
        raw,
        code=RegistryErrorCode.INVALID_CAPABILITIES,
        field="metadata",
    )
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        key_str = str(k)
        if _is_sensitive_key(key_str):
            cleaned[key_str] = "***" if v is not None else None
            continue
        if isinstance(v, Mapping):
            cleaned[key_str] = sanitize_metadata_mapping(v)
        elif isinstance(v, (list, tuple)):
            cleaned[key_str] = [
                sanitize_metadata_mapping(item)
                if isinstance(item, Mapping)
                else redact_value(item)
                for item in v
            ]
        else:
            cleaned[key_str] = redact_value(v)
    return cleaned


def validate_node_id(raw: Any) -> str:
    """校验设备主键 node_id：去首尾空白后非空、长度 1..128 且不含控制字符与非法代理字符。"""
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_NODE_ID,
            "node_id 必须为非空字符串",
            field="node_id",
        )
    stripped = raw.strip()
    if not stripped or len(stripped) > 128 or _CTRL_CHAR_RE.search(stripped):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_NODE_ID,
            f"node_id 格式非法（长度需 1..128 且不含控制字符）: {raw!r}",
            field="node_id",
        )
    _ensure_valid_utf8(stripped, code=RegistryErrorCode.INVALID_NODE_ID, field="node_id")
    return stripped


def validate_display_name(raw: Any) -> str:
    """校验设备显示名称：去首尾空白后非空、长度 1..128 且不含控制字符与非法代理字符。"""
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_DISPLAY_NAME,
            "display_name 必须为非空字符串",
            field="display_name",
        )
    stripped = raw.strip()
    if not stripped or len(stripped) > 128 or _CTRL_CHAR_RE.search(stripped):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_DISPLAY_NAME,
            f"display_name 格式非法（长度需 1..128 且不含控制字符）: {raw!r}",
            field="display_name",
        )
    _ensure_valid_utf8(
        stripped, code=RegistryErrorCode.INVALID_DISPLAY_NAME, field="display_name"
    )
    return stripped


def validate_model_id(raw: Any) -> str:
    """校验设备型号标识：严格匹配 ^[a-z0-9-]{1,64}$。"""
    if not isinstance(raw, str) or not MODEL_ID_RE.fullmatch(raw):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_MODEL_ID,
            f"model_id 必须匹配 ^[a-z0-9-]{{1,64}}$: {raw!r}",
            field="model_id",
        )
    return raw


def validate_model_name(raw: Any, *, required: bool = False) -> str | None:
    """校验型号展示名称：若提供则严格匹配 ^[ !#-\\[\\]-~]{1,128}$（禁止引号、反斜杠与控制符）。"""
    if raw is None:
        if required:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_MODEL_NAME,
                "model_name 为必填项",
                field="model_name",
            )
        return None
    if not isinstance(raw, str) or not MODEL_NAME_RE.fullmatch(raw):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_MODEL_NAME,
            f"model_name 必须为 1..128 位可打印 ASCII（禁止引号与反斜杠）: {raw!r}",
            field="model_name",
        )
    return raw


def validate_device_family(raw: Any, *, default: str = "gadget") -> str:
    """校验设备家族标识（1..64 位小写字母、数字和短横线）。"""
    if raw is None:
        return default
    if not isinstance(raw, str) or not DEVICE_FAMILY_RE.fullmatch(raw):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_DEVICE_FAMILY,
            f"device_family 非法: {raw!r}",
            field="device_family",
        )
    return raw


def validate_platform(raw: Any, *, default: str = "esp32") -> str:
    """校验设备运行平台字段（1..32 非空无控制符字符串，且可编码为 UTF-8）。"""
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_PLATFORM,
            "platform 必须为字符串",
            field="platform",
        )
    stripped = raw.strip()
    if not stripped or len(stripped) > 32 or _CTRL_CHAR_RE.search(stripped):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_PLATFORM,
            f"platform 格式非法: {raw!r}",
            field="platform",
        )
    _ensure_valid_utf8(stripped, code=RegistryErrorCode.INVALID_PLATFORM, field="platform")
    return stripped


def validate_firmware_version(raw: Any) -> str:
    """校验固件版本号（1..64 非空无控制符字符串，且可编码为 UTF-8）。"""
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_FIRMWARE_VERSION,
            "firmware_version/version 必须为字符串",
            field="firmware_version",
        )
    stripped = raw.strip()
    if not stripped or len(stripped) > 64 or _CTRL_CHAR_RE.search(stripped):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_FIRMWARE_VERSION,
            f"firmware_version/version 长度需在 1..64 之间: {raw!r}",
            field="firmware_version",
        )
    _ensure_valid_utf8(
        stripped,
        code=RegistryErrorCode.INVALID_FIRMWARE_VERSION,
        field="firmware_version",
    )
    return stripped


def validate_bot_id(raw: Any, *, required: bool = False) -> str | None:
    """校验 Bot 标识：匹配 ^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$。"""
    if raw is None:
        if required:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_BOT_ID,
                "bot_id 为必填项",
                field="bot_id",
            )
        return None
    if not isinstance(raw, str) or not BOT_ID_RE.fullmatch(raw):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_BOT_ID,
            f"bot_id 格式非法: {raw!r}",
            field="bot_id",
        )
    return raw


def validate_battery_pct(raw: Any) -> int | None:
    """校验设备电量百分比：0..100 整数或 None（明确拒绝布尔值）。"""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_BATTERY_PCT,
            f"battery_pct 必须为 0..100 的整数或 null: {raw!r}",
            field="battery_pct",
        )
    if raw < 0 or raw > 100:
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_BATTERY_PCT,
            f"battery_pct 超出范围 [0, 100]: {raw}",
            field="battery_pct",
        )
    return raw


def validate_guide_bytes(raw: Any, *, required: bool = False) -> str | None:
    """严格按 UTF-8 字节数校验 device.guide（1 <= len(utf-8) <= 4096），拦截孤立代理项。"""
    if raw is None:
        if required:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_GUIDE,
                "guide 不能为空",
                field="guide",
            )
        return None
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_GUIDE,
            "guide 必须为字符串",
            field="guide",
        )
    encoded = _ensure_valid_utf8(raw, code=RegistryErrorCode.INVALID_GUIDE, field="guide")
    if not raw.strip():
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_GUIDE,
            "guide 不能为空白字符串",
            field="guide",
        )
    byte_len = len(encoded)
    if byte_len > MAX_GUIDE_UTF8_BYTES:
        raise RegistryValidationError(
            RegistryErrorCode.GUIDE_TOO_LARGE,
            f"guide 超出 {MAX_GUIDE_UTF8_BYTES} UTF-8 字节上限: 实际 {byte_len} 字节",
            field="guide",
        )
    return raw


def validate_network_ssid(raw: Any) -> str | None:
    """校验可选无线网络 SSID：拒绝控制字符、非法 Unicode 代理字符及超长字符串。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            "network_ssid 必须为字符串",
            field="network_ssid",
        )
    _ensure_valid_utf8(
        raw, code=RegistryErrorCode.INVALID_TUNNEL_CONFIG, field="network_ssid"
    )
    if _CTRL_CHAR_RE.search(raw):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            "network_ssid 不得包含控制字符",
            field="network_ssid",
        )
    stripped = raw.strip()
    if not stripped:
        return None
    if len(stripped) > 128:
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_TUNNEL_CONFIG,
            "network_ssid 长度不得超过 128 字符",
            field="network_ssid",
        )
    return stripped


def normalize_sensors(raw: Any) -> tuple[str, ...]:
    """将传感器名称序列归一化为去重保序元组，单项限制 1..64 字符且无控制符或代理字符。"""
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "sensors 必须为字符串列表",
            field="sensors",
        )
    seen: set[str] = set()
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                f"sensors 元素必须为字符串: {item!r}",
                field="sensors",
            )
        name = item.strip()
        if not name or len(name) > 64 or _CTRL_CHAR_RE.search(name):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                f"传感器名称非法: {item!r}",
                field="sensors",
            )
        _ensure_valid_utf8(name, code=RegistryErrorCode.INVALID_CAPABILITIES, field="sensors")
        if name not in seen:
            seen.add(name)
            result.append(name)
    return tuple(result)


def _extract_explicit_sensors(
    body: Mapping[str, Any],
    raw_caps: Any,
) -> tuple[str, ...] | None:
    """聚合顶层与 capabilities 中的传感器声明列表，过滤布尔值并去重保序。"""
    candidates: list[Any] = []
    raw_top_sensors = body.get("sensors")
    if raw_top_sensors is not None and not isinstance(raw_top_sensors, bool):
        candidates.append(raw_top_sensors)
    if body.get("supported_sensors") is not None:
        candidates.append(body.get("supported_sensors"))
    if isinstance(raw_caps, Mapping):
        if raw_caps.get("sensor_names") is not None:
            candidates.append(raw_caps.get("sensor_names"))
        if raw_caps.get("supported_sensors") is not None:
            candidates.append(raw_caps.get("supported_sensors"))
        raw_cap_sensors = raw_caps.get("sensors")
        if raw_cap_sensors is not None and not isinstance(raw_cap_sensors, bool):
            candidates.append(raw_cap_sensors)

    if not candidates:
        return None

    merged: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        for name in normalize_sensors(candidate):
            if name not in seen:
                seen.add(name)
                merged.append(name)
    return tuple(merged)


def _validate_commands_v2(raw: Any, *, required: bool = False) -> dict[str, dict[str, Any]]:
    """校验富终端 commands_v2 字典结构（命令名拒绝控制字符、空白及代理字符）。"""
    if raw is None:
        if required:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_COMMANDS,
                "commands_v2 为必填映射",
                field="commands_v2",
            )
        return {}
    if not isinstance(raw, Mapping):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_COMMANDS,
            "commands_v2 必须为映射对象",
            field="commands_v2",
        )
    validated: dict[str, dict[str, Any]] = {}
    for cmd_name, spec in raw.items():
        if (
            not isinstance(cmd_name, str)
            or not cmd_name
            or len(cmd_name) > 128
            or _CTRL_CHAR_RE.search(cmd_name)
            or any(ch.isspace() for ch in cmd_name)
        ):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_COMMANDS,
                f"commands_v2 命令名非法: {cmd_name!r}",
                field="commands_v2",
            )
        _ensure_valid_utf8(cmd_name, code=RegistryErrorCode.INVALID_COMMANDS, field="commands_v2")
        if not isinstance(spec, Mapping):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_COMMANDS,
                f"命令 {cmd_name} 规格必须为映射对象",
                field="commands_v2",
            )
        _validate_nested_utf8(spec, code=RegistryErrorCode.INVALID_COMMANDS, field="commands_v2")
        desc = spec.get("description")
        if not isinstance(desc, str) or not desc.strip() or len(desc) > 512:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_COMMANDS,
                f"命令 {cmd_name} 缺少有效的 description (1..512)",
                field="commands_v2",
            )
        timeout_ms = spec.get("timeout_ms")
        if timeout_ms is not None:
            if (
                isinstance(timeout_ms, bool)
                or not isinstance(timeout_ms, int)
                or timeout_ms < 1
                or timeout_ms > 600000
            ):
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_COMMANDS,
                    f"命令 {cmd_name} 的 timeout_ms 必须为 1..600000 整数",
                    field="commands_v2",
                )
        validated[cmd_name] = dict(spec)
    return validated


def _mask_private_ips_in_text(text: str) -> str:
    """将文本中可能暴露内网拓扑的私有、CGNAT、回环、链路本地或未指定 IPv4/CIDR 掩码替换。"""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        ip_part = token.split("/", 1)[0]
        try:
            addr = ipaddress.IPv4Address(ip_part)
        except ipaddress.AddressValueError:
            return token
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_unspecified
            or addr in _CGNAT_NET
        ):
            return "[redacted-ip]"
        return token

    return _IPV4_LITERAL_RE.sub(_replace, text)


def _replace_sensitive_net_kv(match: re.Match[str]) -> str:
    raw_key = match.group("auth_key") or match.group("kv_key") or ""
    key_part = raw_key.strip()
    if len(key_part) >= 2 and key_part[0] == key_part[-1] and key_part[0] in ("'", '"'):
        key_part = key_part[1:-1].strip()
    if not key_part:
        return "***"
    return f"{key_part}=***"


def _mask_secrets_preserving_redacted_spans(text: str) -> str:
    """在调用外部 mask_secrets 兜底前暂存已精确脱敏的占位块，防止中文逗号后的内容被外部正则吞并。"""
    saved_spans: list[str] = []
    # 选择文本中不存在的哨兵前缀，且使用非单词字符避免干扰相邻规则的边界判定
    sentinel_tag = "\x01BBSEC"
    while sentinel_tag in text:
        sentinel_tag += "X"

    def _stash(match: re.Match[str]) -> str:
        idx = len(saved_spans)
        saved_spans.append(match.group(0))
        return f"{sentinel_tag}:{idx}\x02"

    guarded = _PROTECTED_REDACTED_SPAN_RE.sub(_stash, text)
    masked = mask_secrets(guarded, max_chars=0)
    if not saved_spans:
        return masked
    for idx, original in enumerate(saved_spans):
        masked = masked.replace(f"{sentinel_tag}:{idx}\x02", original)
    return masked


def _mask_network_ssid_in_text(text: str, network_ssid: str) -> str:
    """按前后置上下文与键名保护规则脱敏 network_ssid，绝不破坏已脱敏占位块或保留键名。"""
    if not network_ssid or network_ssid in {"***", "[redacted-ssid]", "[redacted-ip]"}:
        return text

    left_bound = (
        r"(?<![A-Za-z0-9_])"
        if network_ssid[0].isascii() and (network_ssid[0].isalnum() or network_ssid[0] == "_")
        else ""
    )
    right_ident_bound = (
        r"(?![A-Za-z0-9_])"
        if network_ssid[-1].isascii() and (network_ssid[-1].isalnum() or network_ssid[-1] == "_")
        else ""
    )
    ssid_pattern = rf"{left_bound}{re.escape(network_ssid)}(?![ \t]*[=:]){right_ident_bound}"
    combined_re = re.compile(
        rf"(?P<protected>{_PROTECTED_REDACTED_SPAN_RE.pattern})|(?P<ssid>{ssid_pattern})"
    )

    def _replace(match: re.Match[str]) -> str:
        if match.group("protected") is not None:
            return match.group("protected")
        return "[redacted-ssid]"

    return combined_re.sub(_replace, text)


def _has_unredacted_secret_in_summary(text: str) -> bool:
    """结合全局审查与本地中文紧邻自保模式，判定摘要文本是否仍残留明文凭据。"""
    found, _ = contains_unredacted_secret(text)
    if found:
        return True
    if _LOCAL_UNREDACTED_TOKEN_PREFIX_RE.search(text):
        return True
    for match in _SENSITIVE_NET_KV_RE.finditer(text):
        raw_val = (match.group("auth_val") or match.group("kv_val") or "").strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
            raw_val = raw_val[1:-1].strip()
        if raw_val and raw_val not in {"***", "[redacted-ip]", "[redacted-ssid]"}:
            return True
    return False


def _collect_protected_summary_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pat in _PROTECTED_SUMMARY_SPAN_PATTERNS:
        for match in pat.finditer(text):
            spans.append((match.start(), match.end()))
    return spans


def _safe_truncate_summary(masked: str, body_budget: int, *, suffix: str = "") -> str:
    """在预算内安全裁剪已脱敏摘要，确保不腰斩占位块或截断标志且零明文凭据残留。"""
    if len(masked) <= body_budget:
        combined = f"{masked}{suffix}"
        if not _has_unredacted_secret_in_summary(combined):
            return combined

    if body_budget <= len(_TRUNCATED_MARKER):
        return f"{_TRUNCATED_MARKER[:max(0, body_budget)]}{suffix}"[:MAX_GUIDE_SUMMARY_CHARS]

    content_limit = body_budget - len(_TRUNCATED_MARKER)
    spans = _collect_protected_summary_spans(masked)
    cut = min(content_limit, len(masked))

    while cut > 0:
        adjusted = False
        # 1. 严禁把 [redacted-ip]、[redacted-ssid]、***、key=*** 等脱敏占位块从中间腰斩
        for start, end in spans:
            if start < cut < end:
                cut = start
                adjusted = True
                break
        if adjusted:
            continue

        # 2. 若裁剪点恰好紧邻连续星号或落入 ASCII 标识符中间，适度向前回退至安全边界
        if cut < len(masked) and (masked[cut - 1] == "*" or masked[cut] == "*"):
            cut -= 1
            continue

        if (
            cut < len(masked)
            and masked[cut - 1].isascii()
            and (masked[cut - 1].isalnum() or masked[cut - 1] in "_-.")
            and masked[cut].isascii()
            and (masked[cut].isalnum() or masked[cut] in "_-.")
        ):
            word_cut = cut
            while (
                word_cut > 0
                and masked[word_cut - 1].isascii()
                and (masked[word_cut - 1].isalnum() or masked[word_cut - 1] in "_-.")
            ):
                word_cut -= 1
            if word_cut > 0 and (cut - word_cut) <= 48:
                cut = word_cut
                continue

        body_part = masked[:cut].rstrip()
        candidate_body = f"{body_part}{_TRUNCATED_MARKER}"
        if len(candidate_body) > body_budget:
            cut -= 1
            continue
        final_candidate = f"{candidate_body}{suffix}"
        if not _has_unredacted_secret_in_summary(final_candidate) and (
            len(final_candidate) <= MAX_GUIDE_SUMMARY_CHARS
        ):
            return final_candidate
        cut -= 1

    fallback = f"{_TRUNCATED_MARKER}{suffix}"
    return fallback[:MAX_GUIDE_SUMMARY_CHARS]


def sanitize_guide_summary(
    guide: str | None,
    *,
    tunnel_ready: bool = False,
    lan_ipv4: str | None = None,
    lan_prefix: int | None = None,
    network_ssid: str | None = None,
    extra_secrets: Sequence[str] = (),
) -> str | None:
    """生成对外暴露的 guide_summary（彻底清洗密钥、内网/CGNAT IP 与 SSID，并安全限幅 512 字符）。"""
    text = (guide or "").strip()
    if text:
        for literal in extra_secrets:
            if literal and len(literal) >= 4:
                text = re.sub(
                    rf"(?<![A-Za-z0-9_]){re.escape(literal)}(?![ \t]*[=:])",
                    "***",
                    text,
                )
        # 1. 先执行中文紧邻令牌前缀与通用敏感键值对脱敏，避免被短 SSID 替换或外部正则破坏语义
        text = _SENSITIVE_TOKEN_PREFIX_RE.sub("***", text)
        text = _SENSITIVE_NET_KV_RE.sub(_replace_sensitive_net_kv, text)
        # 2. 先以边界正则替换带掩码的 CIDR，再扫描私有/CGNAT IPv4，最后边界兜底替换裸 lan_ipv4
        if lan_ipv4 and lan_prefix is not None:
            text = re.sub(
                rf"(?<![\d.]){re.escape(f'{lan_ipv4}/{lan_prefix}')}(?![\d.])",
                "[redacted-ip]",
                text,
            )
        text = _mask_private_ips_in_text(text)
        if lan_ipv4:
            text = re.sub(
                rf"(?<![\d.]){re.escape(lan_ipv4)}(?![\d.])",
                "[redacted-ip]",
                text,
            )
        # 3. 调用外部 mask_secrets 兜底（如遗留前缀与转义 JSON），
        # 同时保护已脱敏占位块不被中文逗号吞并
        text = _mask_secrets_preserving_redacted_spans(text)
        # 4. 最后执行 network_ssid 脱敏，避开键名位置与已脱敏占位块
        if network_ssid:
            text = _mask_network_ssid_in_text(text, network_ssid)

    if tunnel_ready:
        if not text:
            return TUNNEL_READY_SUMMARY_BADGE
        suffix = f" {TUNNEL_READY_SUMMARY_BADGE}"
        body_budget = MAX_GUIDE_SUMMARY_CHARS - len(suffix)
        return _safe_truncate_summary(text, body_budget, suffix=suffix)

    if not text:
        return None
    return _safe_truncate_summary(text, MAX_GUIDE_SUMMARY_CHARS, suffix="")


class CommandSpec(BaseModel):
    """富终端 commands_v2 单条指令能力描述。"""

    model_config = ConfigDict(frozen=True)

    description: str
    required: dict[str, dict[str, Any]] = Field(default_factory=dict)
    optional: dict[str, dict[str, Any]] = Field(default_factory=dict)
    timeout_ms: int | None = None


class ScreenSpec(BaseModel):
    """设备内部屏幕能力模型（含是否支持触控）。"""

    model_config = ConfigDict(frozen=True)

    has_screen: bool = False
    shape: Literal["none", "round", "rect", "epd"] = "none"
    width: int = 0
    height: int = 0
    touch: bool = False


class AudioCapability(BaseModel):
    """设备音频编解码与采样能力声明。"""

    model_config = ConfigDict(frozen=True)

    codecs: tuple[str, ...] = ()
    sample_rates: tuple[int, ...] = ()
    frame_ms: int | None = None


class BoardCapabilities(BaseModel):
    """来自 device.guide capabilities.board 的硬件板级信息。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str | None = None
    width: int | None = None
    height: int | None = None
    round: bool | None = None
    touch: bool | None = None
    safe_inset: int | None = None
    buttons: tuple[str, ...] = ()
    exit_hold: int | None = None


class HardwareDeviceDescriptor(BaseModel):
    """来自 device.guide capabilities.devices[] 的外设或传感器声明。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str
    desc: str | None = None
    fields: tuple[dict[str, Any], ...] = ()
    rate: Any = None
    actions: tuple[Any, ...] = ()
    events: tuple[Any, ...] = ()


class WasmCapabilities(BaseModel):
    """来自 device.guide capabilities.wasm 的沙箱应用能力声明（兼容 DEVICE.md 原生形态）。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    enabled: bool = False
    api: str | None = None
    budget_kb: int | None = None
    device_dir: str | None = None
    api_command: str | bool | None = None
    api_file: str | bool | None = None
    api_parts: int | tuple[str, ...] | None = None


class DeviceCapabilities(BaseModel):
    """统一归一化的设备结构化能力集合，兼容缺失与未知未来字段。"""

    model_config = ConfigDict(frozen=True, extra="ignore")

    board: BoardCapabilities | None = None
    devices: tuple[HardwareDeviceDescriptor, ...] = ()
    wasm: WasmCapabilities | None = None
    buttons: bool = False
    sensors: bool = False
    camera: bool = False
    offline_queue: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class PublicScreenSummary(BaseModel):
    """严格对齐 botbod_list_devices.output.schema.json 的封闭屏幕子模型（严禁包含 touch）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    has_screen: bool
    shape: Literal["none", "round", "rect", "epd"] | None = None
    width: int | None = None
    height: int | None = None

    def to_mcp_dict(self) -> dict[str, Any]:
        """导出符合 MCP 出参 Schema 的字典（剔除 None 可选键）。"""
        return self.model_dump(mode="json", exclude_none=True)


class DevicePublicSummary(BaseModel):
    """严格对齐 botbod_list_devices.output.schema.json 的 10 字段脱敏设备摘要。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str
    display_name: str
    model_id: str
    online: bool
    battery_pct: int | None = None
    screen: PublicScreenSummary | None = None
    sensors: list[str]
    has_camera: bool
    dnd_active: bool
    guide_summary: str | None = None

    def to_mcp_dict(self) -> dict[str, Any]:
        """导出严格对齐 botbod_list_devices.output.schema.json 的字典（剔除 None 可选键）。"""
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "display_name": self.display_name,
            "model_id": self.model_id,
            "online": self.online,
            "sensors": list(self.sensors),
            "has_camera": self.has_camera,
            "dnd_active": self.dnd_active,
        }
        if self.battery_pct is not None:
            payload["battery_pct"] = self.battery_pct
        if self.screen is not None:
            payload["screen"] = self.screen.to_mcp_dict()
        if self.guide_summary is not None:
            payload["guide_summary"] = self.guide_summary
        return payload


def _parse_screen_spec(raw: Any) -> ScreenSpec:
    if raw is None:
        return ScreenSpec()
    if isinstance(raw, ScreenSpec):
        return raw
    if not isinstance(raw, Mapping):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "screen 必须为映射对象",
            field="screen",
        )
    has_screen = raw.get("has_screen")
    if not isinstance(has_screen, bool):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "screen.has_screen 必须为布尔值",
            field="screen.has_screen",
        )
    shape = raw.get("shape", "rect" if has_screen else "none")
    if shape not in _VALID_SCREEN_SHAPES:
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            f"screen.shape 非法: {shape!r}",
            field="screen.shape",
        )
    width = raw.get("width", 0)
    height = raw.get("height", 0)
    if (
        isinstance(width, bool)
        or not isinstance(width, int)
        or width < 0
        or isinstance(height, bool)
        or not isinstance(height, int)
        or height < 0
    ):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "screen.width 与 height 必须为非负整数",
            field="screen",
        )
    touch = bool(raw.get("touch", False))
    return ScreenSpec(
        has_screen=has_screen,
        shape=shape,
        width=width,
        height=height,
        touch=touch,
    )


def _parse_audio_capability(raw: Any, *, required: bool = False) -> AudioCapability | None:
    if raw is None:
        if required:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "audio 为必填对象",
                field="audio",
            )
        return None
    if isinstance(raw, AudioCapability):
        return raw
    if not isinstance(raw, Mapping):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "audio 必须为映射对象",
            field="audio",
        )
    raw_codecs = raw.get("codecs", ())
    if isinstance(raw_codecs, (str, bytes)) or not isinstance(raw_codecs, Sequence):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "audio.codecs 必须为列表",
            field="audio.codecs",
        )
    codecs = tuple(str(c) for c in raw_codecs)
    _validate_nested_utf8(
        codecs, code=RegistryErrorCode.INVALID_CAPABILITIES, field="audio.codecs"
    )
    if required and (not codecs or any(c not in _VALID_AUDIO_CODECS for c in codecs)):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            f"audio.codecs 包含不支持的编码或为空: {codecs!r}",
            field="audio.codecs",
        )
    raw_rates = raw.get("sample_rates", ())
    if isinstance(raw_rates, (str, bytes)) or not isinstance(raw_rates, Sequence):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "audio.sample_rates 必须为列表",
            field="audio.sample_rates",
        )
    rates: list[int] = []
    for r in raw_rates:
        if isinstance(r, bool) or not isinstance(r, int):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                f"audio.sample_rates 元素必须为整数: {r!r}",
                field="audio.sample_rates",
            )
        rates.append(r)
    if required and (not rates or any(r not in _VALID_SAMPLE_RATES for r in rates)):
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            f"audio.sample_rates 包含不支持的采样率或为空: {rates!r}",
            field="audio.sample_rates",
        )
    frame_ms = raw.get("frame_ms")
    if frame_ms is not None:
        if isinstance(frame_ms, bool) or not isinstance(frame_ms, int):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                f"audio.frame_ms 必须为整数: {frame_ms!r}",
                field="audio.frame_ms",
            )
        if required and frame_ms not in _VALID_FRAME_MS:
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                f"audio.frame_ms 不在允许集合内: {frame_ms}",
                field="audio.frame_ms",
            )
    elif required:
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "audio.frame_ms 为必填整数",
            field="audio.frame_ms",
        )
    return AudioCapability(codecs=codecs, sample_rates=tuple(rates), frame_ms=frame_ms)


def extract_capabilities_and_views(
    raw_caps: Mapping[str, Any] | DeviceCapabilities | None,
    *,
    fallback_screen: ScreenSpec | None = None,
    explicit_sensors: Sequence[str] | None = None,
    explicit_has_camera: bool | None = None,
) -> tuple[DeviceCapabilities, ScreenSpec, tuple[str, ...], bool]:
    """容错解析 device.guide 与 device.manifest 能力对象，自动提取 screen/sensors/has_camera。"""
    if isinstance(raw_caps, DeviceCapabilities):
        caps_dict = raw_caps.model_dump(mode="python")
    elif raw_caps is None:
        caps_dict = {}
    elif isinstance(raw_caps, Mapping):
        caps_dict = dict(raw_caps)
    else:
        raise RegistryValidationError(
            RegistryErrorCode.INVALID_CAPABILITIES,
            "capabilities 必须为映射对象",
            field="capabilities",
        )
    _validate_nested_utf8(
        caps_dict, code=RegistryErrorCode.INVALID_CAPABILITIES, field="capabilities"
    )

    board_obj: BoardCapabilities | None = None
    raw_board = caps_dict.get("board")
    if isinstance(raw_board, Mapping):
        raw_btns = raw_board.get("buttons") or ()
        btn_tuple = (
            tuple(str(b) for b in raw_btns)
            if isinstance(raw_btns, Sequence) and not isinstance(raw_btns, (str, bytes))
            else ()
        )
        board_obj = BoardCapabilities(
            name=str(raw_board["name"]) if raw_board.get("name") is not None else None,
            width=(
                raw_board.get("width")
                if isinstance(raw_board.get("width"), int)
                and not isinstance(raw_board.get("width"), bool)
                else None
            ),
            height=(
                raw_board.get("height")
                if isinstance(raw_board.get("height"), int)
                and not isinstance(raw_board.get("height"), bool)
                else None
            ),
            round=raw_board.get("round") if isinstance(raw_board.get("round"), bool) else None,
            touch=raw_board.get("touch") if isinstance(raw_board.get("touch"), bool) else None,
            safe_inset=(
                raw_board.get("safe_inset")
                if isinstance(raw_board.get("safe_inset"), int)
                and not isinstance(raw_board.get("safe_inset"), bool)
                else None
            ),
            buttons=btn_tuple,
            exit_hold=(
                raw_board.get("exit_hold")
                if isinstance(raw_board.get("exit_hold"), int)
                and not isinstance(raw_board.get("exit_hold"), bool)
                else None
            ),
        )

    devices_list: list[HardwareDeviceDescriptor] = []
    derived_sensors: list[str] = []
    camera_from_devices = False
    raw_devices = caps_dict.get("devices")
    if isinstance(raw_devices, Sequence) and not isinstance(raw_devices, (str, bytes)):
        for item in raw_devices:
            if not isinstance(item, Mapping):
                continue
            dev_name = str(item.get("name", "")).strip()
            if not dev_name:
                continue
            raw_fields = item.get("fields") or ()
            fields_list: list[dict[str, Any]] = []
            if isinstance(raw_fields, Sequence) and not isinstance(raw_fields, (str, bytes)):
                for f in raw_fields:
                    if isinstance(f, Mapping):
                        f_dict = dict(f)
                        fields_list.append(f_dict)
                        f_name = str(f_dict.get("name", "")).strip()
                        if f_name:
                            derived_sensors.append(f_name)
            if not fields_list and "camera" not in dev_name.lower():
                derived_sensors.append(dev_name)
            if "camera" in dev_name.lower():
                camera_from_devices = True
            actions = item.get("actions") or ()
            events = item.get("events") or ()
            devices_list.append(
                HardwareDeviceDescriptor(
                    name=dev_name,
                    desc=str(item["desc"]) if item.get("desc") is not None else None,
                    fields=tuple(fields_list),
                    rate=item.get("rate"),
                    actions=(
                        tuple(actions)
                        if isinstance(actions, Sequence) and not isinstance(actions, (str, bytes))
                        else ()
                    ),
                    events=(
                        tuple(events)
                        if isinstance(events, Sequence) and not isinstance(events, (str, bytes))
                        else ()
                    ),
                )
            )

    wasm_obj: WasmCapabilities | None = None
    raw_wasm = caps_dict.get("wasm")
    if isinstance(raw_wasm, Mapping):
        raw_parts = raw_wasm.get("api_parts")
        parsed_parts: int | tuple[str, ...] | None = None
        if isinstance(raw_parts, int) and not isinstance(raw_parts, bool):
            parsed_parts = raw_parts if raw_parts >= 0 else None
        elif isinstance(raw_parts, Sequence) and not isinstance(raw_parts, (str, bytes)):
            parsed_parts = tuple(str(p) for p in raw_parts)

        raw_api_cmd = raw_wasm.get("api_command")
        parsed_api_cmd: str | bool | None = None
        if isinstance(raw_api_cmd, bool):
            parsed_api_cmd = raw_api_cmd
        elif isinstance(raw_api_cmd, str) and raw_api_cmd.strip():
            parsed_api_cmd = raw_api_cmd.strip()

        raw_api_file = raw_wasm.get("api_file")
        parsed_api_file: str | bool | None = None
        if isinstance(raw_api_file, bool):
            parsed_api_file = raw_api_file
        elif isinstance(raw_api_file, str) and raw_api_file.strip():
            parsed_api_file = raw_api_file.strip()

        wasm_obj = WasmCapabilities(
            enabled=bool(raw_wasm.get("enabled", False)),
            api=str(raw_wasm["api"]) if raw_wasm.get("api") is not None else None,
            budget_kb=(
                raw_wasm.get("budget_kb")
                if isinstance(raw_wasm.get("budget_kb"), int)
                and not isinstance(raw_wasm.get("budget_kb"), bool)
                else None
            ),
            device_dir=(
                str(raw_wasm["device_dir"]) if raw_wasm.get("device_dir") is not None else None
            ),
            api_command=parsed_api_cmd,
            api_file=parsed_api_file,
            api_parts=parsed_parts,
        )

    known_keys = {
        "board",
        "devices",
        "wasm",
        "buttons",
        "sensors",
        "camera",
        "offline_queue",
        "extra",
    }
    extra_fields = {str(k): v for k, v in caps_dict.items() if str(k) not in known_keys}
    if isinstance(caps_dict.get("extra"), Mapping):
        for k, v in caps_dict["extra"].items():
            extra_fields[str(k)] = v

    buttons_flag = bool(caps_dict.get("buttons", False)) or bool(board_obj and board_obj.buttons)
    sensors_flag = bool(caps_dict.get("sensors", False)) or bool(derived_sensors)
    camera_flag = (
        bool(explicit_has_camera)
        if explicit_has_camera is not None
        else (bool(caps_dict.get("camera", False)) or camera_from_devices)
    )
    offline_queue_flag = bool(caps_dict.get("offline_queue", False))

    caps_model = DeviceCapabilities(
        board=board_obj,
        devices=tuple(devices_list),
        wasm=wasm_obj,
        buttons=buttons_flag,
        sensors=sensors_flag,
        camera=camera_flag,
        offline_queue=offline_queue_flag,
        extra=sanitize_metadata_mapping(extra_fields),
    )

    if fallback_screen is not None:
        resolved_screen = fallback_screen
    elif board_obj is not None:
        w = board_obj.width or 0
        h = board_obj.height or 0
        has_scr = w > 0 and h > 0
        shape: Literal["none", "round", "rect", "epd"] = (
            "round" if board_obj.round else ("rect" if has_scr else "none")
        )
        resolved_screen = ScreenSpec(
            has_screen=has_scr,
            shape=shape,
            width=max(0, w),
            height=max(0, h),
            touch=bool(board_obj.touch),
        )
    else:
        resolved_screen = ScreenSpec()

    merged_sensors_raw = list(derived_sensors)
    if explicit_sensors is not None:
        merged_sensors_raw.extend(explicit_sensors)
    resolved_sensors = normalize_sensors(merged_sensors_raw)

    return caps_model, resolved_screen, resolved_sensors, camera_flag


class DeviceRegistrationInput(BaseModel):
    """三端协议统一归一化后的设备注册入参模型。"""

    model_config = ConfigDict(frozen=True)

    node_id: str
    protocol: DeviceProtocol
    display_name: str
    platform: str
    firmware_version: str
    device_family: str
    model_id: str
    model_name: str | None = None
    is_wakeup_supported: bool = False
    active_bot_id: str | None = None
    allowed_bots: tuple[str, ...] = ()
    allowed_bots_restricted: bool = False
    allowed_bots_explicit: bool = False
    battery_pct: int | None = None
    screen: ScreenSpec = Field(default_factory=ScreenSpec)
    audio: AudioCapability | None = None
    sensors: tuple[str, ...] = ()
    has_camera: bool = False
    capabilities: DeviceCapabilities = Field(default_factory=DeviceCapabilities)
    commands_v2: dict[str, dict[str, Any]] = Field(default_factory=dict)
    guide: str | None = None
    extra_metadata: dict[str, Any] = Field(default_factory=dict)
    lan_ipv4: str | None = None
    lan_prefix: int | None = None
    lan_cidr: str | None = None
    network_ssid: str | None = None
    tunnel_enabled: bool = False

    @classmethod
    def from_bbp_manifest(cls, payload: Mapping[str, Any]) -> DeviceRegistrationInput:
        """从 BBP-Lite/1.0 device.manifest（完整信封或 payload）构建统一注册输入。"""
        if not isinstance(payload, Mapping):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_NODE_ID,
                "BBP-Lite device.manifest 载荷必须为映射对象",
            )
        raw_body = payload.get("payload")
        body = raw_body if isinstance(raw_body, Mapping) else payload

        node_id = validate_node_id(body.get("node_id"))
        model_id = validate_model_id(body.get("model_id"))
        display_name = validate_display_name(body.get("display_name"))
        firmware_version = validate_firmware_version(body.get("firmware_version"))
        device_family = validate_device_family(body.get("device_family"), default="bbp-lite")
        platform = validate_platform(body.get("platform"), default="bbp-lite")
        raw_meta = body.get("metadata") if isinstance(body.get("metadata"), Mapping) else {}
        raw_model_name = (
            body.get("model_name")
            if body.get("model_name") is not None
            else raw_meta.get("model_name")
        )
        model_name = validate_model_name(raw_model_name, required=False)
        active_bot_id = validate_bot_id(body.get("active_bot_id"), required=False)
        battery_pct = validate_battery_pct(body.get("battery_pct"))
        guide = validate_guide_bytes(body.get("guide"), required=False)
        audio = _parse_audio_capability(body.get("audio"), required=True)

        # 富终端可选扩展：commands_v2 本地扩展指令注册与局域网三层隧道元数据
        commands_v2 = (
            _validate_commands_v2(body.get("commands_v2"), required=False)
            if body.get("commands_v2") is not None
            else {}
        )
        lan_ip_val = raw_meta.get("lan_ipv4") if "lan_ipv4" in raw_meta else body.get("lan_ipv4")
        lan_prefix_val = (
            raw_meta.get("lan_prefix") if "lan_prefix" in raw_meta else body.get("lan_prefix")
        )
        has_lan_ip = lan_ip_val is not None
        has_lan_prefix = lan_prefix_val is not None
        lan_endpoint: TunnelLanEndpoint | None = None
        if has_lan_ip or has_lan_prefix:
            if not (has_lan_ip and has_lan_prefix):
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_TUNNEL_CONFIG,
                    "lan_ipv4 与 lan_prefix 必须同时提供",
                    field="metadata",
                    node_id=node_id,
                )
            lan_endpoint = validate_lan_endpoint(lan_ip_val, lan_prefix_val)

        network_ssid = validate_network_ssid(
            raw_meta.get("network_ssid")
            if "network_ssid" in raw_meta
            else body.get("network_ssid")
        )
        reserved_meta_keys = {"model_name", "lan_ipv4", "lan_prefix", "network_ssid"}
        extra_meta_raw = {
            str(k): v for k, v in raw_meta.items() if str(k) not in reserved_meta_keys
        }
        extra_metadata = sanitize_metadata_mapping(extra_meta_raw) if extra_meta_raw else {}

        raw_caps = body.get("capabilities")
        if not isinstance(raw_caps, Mapping):
            raise RegistryValidationError(
                RegistryErrorCode.INVALID_CAPABILITIES,
                "BBP-Lite device.manifest 必须包含 capabilities 对象",
                field="capabilities",
                node_id=node_id,
            )
        raw_reported_lang = (
            body.get("lang")
            or body.get("locale")
            or raw_meta.get("lang")
            or raw_meta.get("locale")
            or raw_caps.get("lang")
            or raw_caps.get("locale")
        )
        if isinstance(raw_reported_lang, str) and raw_reported_lang.strip():
            extra_metadata["lang"] = normalize_lang(raw_reported_lang)
        for req_cap in ("buttons", "sensors", "camera", "offline_queue"):
            if not isinstance(raw_caps.get(req_cap), bool):
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_CAPABILITIES,
                    f"BBP-Lite capabilities.{req_cap} 必须为布尔值",
                    field=f"capabilities.{req_cap}",
                    node_id=node_id,
                )

        explicit_screen = (
            _parse_screen_spec(body.get("screen")) if body.get("screen") is not None else None
        )
        explicit_sensors = _extract_explicit_sensors(body, raw_caps)
        explicit_cam = (
            body.get("has_camera") if isinstance(body.get("has_camera"), bool) else None
        )
        caps_model, resolved_screen, resolved_sensors, resolved_cam = (
            extract_capabilities_and_views(
                raw_caps,
                fallback_screen=explicit_screen,
                explicit_sensors=explicit_sensors,
                explicit_has_camera=explicit_cam,
            )
        )

        raw_allowed_bots = body.get("allowed_bots")
        allowed_bots_explicit = raw_allowed_bots is not None
        allowed_bots: tuple[str, ...] = ()
        if raw_allowed_bots is not None:
            if isinstance(raw_allowed_bots, (str, bytes)) or not isinstance(
                raw_allowed_bots, Sequence
            ):
                raise RegistryValidationError(
                    RegistryErrorCode.INVALID_BOT_ID,
                    "allowed_bots 必须为字符串列表",
                    field="allowed_bots",
                    node_id=node_id,
                )
            allowed_bots = tuple(validate_bot_id(b, required=True) or "" for b in raw_allowed_bots)

        return cls(
            node_id=node_id,
            protocol=DeviceProtocol.BBP_LITE,
            display_name=display_name,
            platform=platform,
            firmware_version=firmware_version,
            device_family=device_family,
            model_id=model_id,
            model_name=model_name,
            is_wakeup_supported=bool(body.get("is_wakeup_supported", False)),
            active_bot_id=active_bot_id,
            allowed_bots=allowed_bots,
            allowed_bots_explicit=allowed_bots_explicit,
            battery_pct=battery_pct,
            screen=resolved_screen,
            audio=audio,
            sensors=resolved_sensors,
            has_camera=resolved_cam,
            capabilities=caps_model,
            commands_v2=commands_v2,
            guide=guide,
            extra_metadata=extra_metadata,
            lan_ipv4=lan_endpoint.lan_ipv4 if lan_endpoint else None,
            lan_prefix=lan_endpoint.lan_prefix if lan_endpoint else None,
            lan_cidr=lan_endpoint.lan_cidr if lan_endpoint else None,
            network_ssid=network_ssid,
            tunnel_enabled=lan_endpoint is not None,
        )

class DeviceRecord(BaseModel):
    """注册表内部持久化设备完整领域模型（严禁直接整体返回给外部 MCP 调用方）。"""

    model_config = ConfigDict(frozen=True)

    node_id: str
    protocol: DeviceProtocol
    display_name: str
    platform: str
    firmware_version: str
    device_family: str
    model_id: str
    model_name: str | None = None
    is_wakeup_supported: bool = False
    online: bool = True
    unregistered: bool = False
    active_bot_id: str | None = None
    allowed_bots: tuple[str, ...] = ()
    allowed_bots_restricted: bool = False
    dnd_active: bool = False
    screen_locked: bool = False
    has_camera: bool = False
    camera_authorized: bool = False
    battery_pct: int | None = None
    battery_mv: int | None = None
    charging: bool | None = None
    usb_present: bool | None = None
    battery_present: bool | None = None
    screen: ScreenSpec = Field(default_factory=ScreenSpec)
    audio: AudioCapability | None = None
    sensors: tuple[str, ...] = ()
    capabilities: DeviceCapabilities = Field(default_factory=DeviceCapabilities)
    commands_v2: dict[str, dict[str, Any]] = Field(default_factory=dict)
    guide: str | None = None
    extra_metadata: dict[str, Any] = Field(default_factory=dict)
    lan_ipv4: str | None = None
    lan_prefix: int | None = None
    lan_cidr: str | None = None
    network_ssid: str | None = None
    hub_virtual_ipv4: str = TUNNEL_HUB_VIRTUAL_IPV4
    tunnel_enabled: bool = False
    registered_at_ms: int = 0
    updated_at_ms: int = 0
    last_seen_at_ms: int = 0
    offline_at_ms: int | None = None
    unregistered_at_ms: int | None = None

    @property
    def tunnel_ready(self) -> bool:
        """判断设备是否同时处于在线态、未注销且具备合法三层隧道元数据。"""
        return bool(
            self.online
            and not self.unregistered
            and self.tunnel_enabled
            and self.lan_ipv4 is not None
            and self.lan_prefix is not None
        )

    @property
    def supports_botbod_extensions(self) -> bool:
        """判断设备是否经 PRODUCT_CONTROL_COMPONENT 注册了 botbod.* 扩展指令。"""
        return any(cmd.startswith("botbod.") for cmd in self.commands_v2)

    @property
    def supported_commands(self) -> frozenset[str]:
        """聚合设备 manifest.capabilities.supported_commands 与 commands_v2 声明的命令全集。"""
        cmds: set[str] = set()
        raw_supported = (self.capabilities.extra or {}).get("supported_commands")
        if isinstance(raw_supported, Sequence) and not isinstance(raw_supported, (str, bytes)):
            for item in raw_supported:
                if isinstance(item, str) and item.strip():
                    cmds.add(item.strip())
        for cmd_name in self.commands_v2:
            if isinstance(cmd_name, str) and cmd_name.strip():
                cmds.add(cmd_name.strip())
        return frozenset(cmds)

    def to_policy_state(self) -> DevicePolicyState:
        """投影为供 PolicyEngine 消费的不可变设备安全快照。"""
        return DevicePolicyState(
            node_id=self.node_id,
            online=bool(self.online and not self.unregistered),
            dnd_active=self.dnd_active,
            screen_locked=self.screen_locked,
            has_camera=self.has_camera,
            camera_authorized=self.camera_authorized,
            sensors=self.sensors,
            allowed_bots=self.allowed_bots,
            allowed_bots_restricted=self.allowed_bots_restricted,
        )

    def to_public_summary(
        self,
        *,
        include_guide: bool = False,
        global_dnd_enabled: bool = False,
    ) -> DevicePublicSummary:
        """通过正向白名单投影生成严格脱敏且符合 MCP Schema 的设备公开摘要。"""
        public_screen = PublicScreenSummary(
            has_screen=self.screen.has_screen,
            shape=self.screen.shape if self.screen.has_screen else "none",
            width=self.screen.width if self.screen.has_screen else 0,
            height=self.screen.height if self.screen.has_screen else 0,
        )
        guide_summary: str | None = None
        if include_guide:
            guide_summary = sanitize_guide_summary(
                self.guide,
                tunnel_ready=self.tunnel_ready,
                lan_ipv4=self.lan_ipv4,
                lan_prefix=self.lan_prefix,
                network_ssid=self.network_ssid,
            )

        return DevicePublicSummary(
            node_id=self.node_id,
            display_name=self.display_name,
            model_id=self.model_id,
            online=bool(self.online and not self.unregistered),
            battery_pct=self.battery_pct,
            screen=public_screen,
            sensors=list(self.sensors),
            has_camera=self.has_camera,
            dnd_active=bool(self.dnd_active or global_dnd_enabled),
            guide_summary=guide_summary,
        )


def validate_node_id_silent(raw: str) -> str | None:
    """尝试规范化 node_id，不合法时返回 None（供只读布尔查询使用）。"""
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or len(stripped) > 128 or _CTRL_CHAR_RE.search(stripped):
        return None
    try:
        stripped.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return stripped


def validate_tunnel_lan_pair(raw_ip: Any, raw_prefix: Any) -> TunnelLanEndpoint:
    """透传校验局域网 IPv4 与前缀组合的快捷入口。"""
    return validate_lan_endpoint(raw_ip, raw_prefix)
