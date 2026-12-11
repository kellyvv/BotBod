"""BotBod 中枢全局配置管理与环境变量注入契约。"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_MEDIA_DISABLED_VALUES = frozenset({"", "0", "false", "no", "off", "disabled", "none"})
_SECRET_FIELDS = frozenset(
    {
        "provisioning_hmac_secret",
        "oauth_shared_secret",
        "oauth_public_key",
    }
)


class ConfigError(ValueError):
    """配置加载或校验失败异常。"""


def _parse_bool(raw: Any, *, field_name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"配置项 {field_name} 布尔值非法: {raw!r}")


def _parse_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, (bool, float)):
        raise ConfigError(f"配置项 {field_name} 不接受布尔值或浮点数: {raw!r}")
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"配置项 {field_name} 必须为整数: {raw!r}") from exc


def _parse_float(raw: Any, *, field_name: str) -> float:
    if isinstance(raw, bool):
        raise ConfigError(f"配置项 {field_name} 不接受布尔值")
    try:
        parsed = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"配置项 {field_name} 必须为浮点数: {raw!r}") from exc
    if not math.isfinite(parsed):
        raise ConfigError(f"配置项 {field_name} 必须为有限浮点数: {raw!r}")
    return parsed


def _parse_nodes_set(raw: Any, *, field_name: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, (set, frozenset, list, tuple)):
        items: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                raise ConfigError(f"配置项 {field_name} 节点名必须为字符串: {item!r}")
            stripped = item.strip()
            if stripped:
                items.append(stripped)
        return frozenset(items)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return frozenset()
        if text.startswith("{"):
            raise ConfigError(
                f"配置项 {field_name} 不接受 JSON 对象，请提供节点数组或逗号分隔字符串"
            )
        if text.lower() in {"null", "true", "false"}:
            raise ConfigError(f"配置项 {field_name} 不接受非节点集合字面量: {text!r}")
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"配置项 {field_name} 的 JSON 数组解析失败: {exc}") from exc
            if not isinstance(parsed, list):
                raise ConfigError(f"配置项 {field_name} 必须为 JSON 数组")
            json_items: list[str] = []
            for item in parsed:
                if not isinstance(item, str):
                    raise ConfigError(f"配置项 {field_name} 节点名必须为字符串: {item!r}")
                stripped = item.strip()
                if stripped:
                    json_items.append(stripped)
            return frozenset(json_items)
        return frozenset(part.strip() for part in text.split(",") if part.strip())
    raise ConfigError(f"配置项 {field_name} 类型非法: {type(raw).__name__}")


def _mask_config_secret(value: str | None) -> str | None:
    if value is None:
        return None
    return f"<redacted:len={len(value)}>"


class HubConfig(BaseModel):
    """BotBod 中枢运行时配置（冻结不可变且禁止未知顶层键）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    http_host: str = "127.0.0.1"
    http_port: int = Field(default=8080, ge=1, le=65535)
    mcp_port: int = Field(default=8081, ge=1, le=65535)
    db_path: Path = Path("data/botbod.sqlite3")
    audit_ledger_path: Path = Path("data/audit-ledger.jsonl")
    plugins_dir: Path = Path("adapters")

    provisioning_hmac_secret: str | None = None
    oauth_public_key: str | None = None
    oauth_shared_secret: str | None = None

    approval_timeout_s: float = Field(default=60.0, gt=0.0)
    sensor_probe_timeout_s: float = Field(default=0.35, gt=0.0)
    dnd_enabled: bool = False
    camera_authorized_nodes: frozenset[str] = Field(default_factory=frozenset)
    require_approval_for_camera: bool = False
    media_stub_mode: str = "disabled"
    disable_public_endpoints: bool = False

    tls_cert_path: Path | None = None
    tls_key_path: Path | None = None
    tls_ca_path: Path | None = None

    max_volume_pct: int = Field(default=85, ge=0, le=100)
    card_rate_limit_per_min: int = Field(default=12, ge=1)
    card_rate_window_s: float = Field(default=60.0, gt=0.0)

    config_file: Path | None = None
    extra_sections: dict[str, Any] = Field(default_factory=dict)

    @field_validator("approval_timeout_s", "card_rate_window_s", "sensor_probe_timeout_s")
    @classmethod
    def _validate_finite_positive_float(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("配置项必须为大于 0 的有限浮点数")
        return value

    @field_validator("http_host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("http_host 不能为空")
        return stripped

    @field_validator("provisioning_hmac_secret", "oauth_public_key", "oauth_shared_secret")
    @classmethod
    def _normalize_optional_secret(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None

    @field_validator("media_stub_mode")
    @classmethod
    def _normalize_media_stub_mode(cls, value: str) -> str:
        return value.strip() or "disabled"

    @property
    def media_stub_enabled(self) -> bool:
        """判断本地确定性媒体桩是否处于激活状态。"""
        return self.media_stub_mode.strip().lower() not in _MEDIA_DISABLED_VALUES

    @property
    def tls_enabled(self) -> bool:
        """判断是否已配置本地 TLS 证书与私钥。"""
        return self.tls_cert_path is not None and self.tls_key_path is not None

    def redacted_dict(self) -> dict[str, Any]:
        """返回对全部密钥、私钥与签名凭据脱敏后的配置字典。"""
        raw = self.model_dump(mode="python")
        for key in _SECRET_FIELDS:
            raw[key] = _mask_config_secret(raw.get(key))
        raw["camera_authorized_nodes"] = sorted(self.camera_authorized_nodes)
        for path_key in (
            "db_path",
            "audit_ledger_path",
            "plugins_dir",
            "tls_cert_path",
            "tls_key_path",
            "tls_ca_path",
            "config_file",
        ):
            val = raw.get(path_key)
            if isinstance(val, Path):
                raw[path_key] = str(val)
        if raw.get("extra_sections"):
            # 方法体内延迟导入，避免与 security/__init__.py 产生循环导入
            from botbod_hub.security.redaction import redact_value

            raw["extra_sections"] = redact_value(raw["extra_sections"])
        return raw

    def __repr__(self) -> str:
        safe = self.redacted_dict()
        return (
            f"HubConfig(http_host={safe['http_host']!r}, http_port={safe['http_port']}, "
            f"mcp_port={safe['mcp_port']}, db_path={safe['db_path']!r}, "
            f"audit_ledger_path={safe['audit_ledger_path']!r}, "
            f"provisioning_hmac_secret={safe['provisioning_hmac_secret']!r}, "
            f"oauth_public_key={safe['oauth_public_key']!r}, "
            f"oauth_shared_secret={safe['oauth_shared_secret']!r})"
        )


_ENV_PARSERS: dict[str, tuple[str, Any]] = {
    "BOTBOD_HTTP_HOST": ("http_host", lambda v: str(v)),
    "BOTBOD_HTTP_PORT": ("http_port", lambda v: _parse_int(v, field_name="http_port")),
    "BOTBOD_MCP_PORT": ("mcp_port", lambda v: _parse_int(v, field_name="mcp_port")),
    "BOTBOD_DB_PATH": ("db_path", lambda v: Path(str(v))),
    "BOTBOD_AUDIT_LEDGER_PATH": ("audit_ledger_path", lambda v: Path(str(v))),
    "BOTBOD_PLUGINS_DIR": ("plugins_dir", lambda v: Path(str(v))),
    "BOTBOD_PROVISIONING_HMAC_SECRET": ("provisioning_hmac_secret", lambda v: str(v)),
    "BOTBOD_OAUTH_PUBLIC_KEY": ("oauth_public_key", lambda v: str(v)),
    "BOTBOD_OAUTH_SHARED_SECRET": ("oauth_shared_secret", lambda v: str(v)),
    "BOTBOD_APPROVAL_TIMEOUT_S": (
        "approval_timeout_s",
        lambda v: _parse_float(v, field_name="approval_timeout_s"),
    ),
    "BOTBOD_SENSOR_PROBE_TIMEOUT_S": (
        "sensor_probe_timeout_s",
        lambda v: _parse_float(v, field_name="sensor_probe_timeout_s"),
    ),
    "BOTBOD_DND_ENABLED": ("dnd_enabled", lambda v: _parse_bool(v, field_name="dnd_enabled")),
    "BOTBOD_CAMERA_AUTHORIZED_NODES": (
        "camera_authorized_nodes",
        lambda v: _parse_nodes_set(v, field_name="camera_authorized_nodes"),
    ),
    "BOTBOD_REQUIRE_APPROVAL_FOR_CAMERA": (
        "require_approval_for_camera",
        lambda v: _parse_bool(v, field_name="require_approval_for_camera"),
    ),
    "BOTBOD_MEDIA_STUB_MODE": ("media_stub_mode", lambda v: str(v)),
    "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": (
        "disable_public_endpoints",
        lambda v: _parse_bool(v, field_name="disable_public_endpoints"),
    ),
    "BOTBOD_TLS_CERT_PATH": ("tls_cert_path", lambda v: Path(str(v)) if str(v).strip() else None),
    "BOTBOD_TLS_KEY_PATH": ("tls_key_path", lambda v: Path(str(v)) if str(v).strip() else None),
    "BOTBOD_TLS_CA_PATH": ("tls_ca_path", lambda v: Path(str(v)) if str(v).strip() else None),
    "BOTBOD_MAX_VOLUME_PCT": (
        "max_volume_pct",
        lambda v: _parse_int(v, field_name="max_volume_pct"),
    ),
    "BOTBOD_CARD_RATE_LIMIT_PER_MIN": (
        "card_rate_limit_per_min",
        lambda v: _parse_int(v, field_name="card_rate_limit_per_min"),
    ),
    "BOTBOD_CARD_RATE_WINDOW_S": (
        "card_rate_window_s",
        lambda v: _parse_float(v, field_name="card_rate_window_s"),
    ),
}

_KNOWN_FIELDS = frozenset(HubConfig.model_fields.keys()) - {"config_file", "extra_sections"}
_EXTRA_SECTION_KEYS = frozenset({"bots", "adapters", "policy", "media", "gateways", "mcp"})


def _load_config_mapping(file_path: Path) -> dict[str, Any]:
    if not file_path.exists():
        raise ConfigError(f"配置文件不存在: {file_path}")
    if not file_path.is_file():
        raise ConfigError(f"配置文件路径不是普通文件: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix not in {".json", ".yaml", ".yml"}:
        raise ConfigError(f"不支持的配置文件格式 {suffix!r}，仅支持 .json/.yaml/.yml")

    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"读取配置文件失败: {exc}") from exc

    try:
        if suffix == ".json":
            loaded = json.loads(raw_text)
        else:
            loaded = yaml.safe_load(raw_text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"解析配置文件 {file_path} 失败: {exc}") from exc

    if not isinstance(loaded, dict):
        raise ConfigError(f"配置文件 {file_path} 顶层必须是映射对象")
    return loaded


def _normalize_field_value(field_name: str, value: Any) -> Any:
    if field_name in {"http_port", "mcp_port", "max_volume_pct", "card_rate_limit_per_min"}:
        return _parse_int(value, field_name=field_name)
    if field_name in {"approval_timeout_s", "card_rate_window_s", "sensor_probe_timeout_s"}:
        return _parse_float(value, field_name=field_name)
    if field_name in {"dnd_enabled", "disable_public_endpoints"}:
        return _parse_bool(value, field_name=field_name)
    if field_name == "camera_authorized_nodes":
        return _parse_nodes_set(value, field_name=field_name)
    if field_name in {
        "db_path",
        "audit_ledger_path",
        "plugins_dir",
        "tls_cert_path",
        "tls_key_path",
        "tls_ca_path",
    }:
        if value is None:
            return None
        return Path(str(value))
    return value


def load_config(
    config_file: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> HubConfig:
    """按 overrides > 环境变量 > 配置文件 > 默认值 的优先级加载中枢配置。"""
    env_map = os.environ if env is None else env

    explicit_file: Path | None = None
    if config_file is not None and str(config_file).strip():
        explicit_file = Path(config_file)
    elif env_map.get("BOTBOD_CONFIG_FILE", "").strip():
        explicit_file = Path(env_map["BOTBOD_CONFIG_FILE"].strip())

    merged: dict[str, Any] = {}
    extra_sections: dict[str, Any] = {}

    if explicit_file is not None:
        file_data = _load_config_mapping(explicit_file)
        for key, value in file_data.items():
            if key in _KNOWN_FIELDS:
                merged[key] = _normalize_field_value(key, value)
            elif key in _EXTRA_SECTION_KEYS:
                extra_sections[key] = value
            else:
                raise ConfigError(f"配置文件包含未知顶层配置项: {key}")
        merged["config_file"] = explicit_file

    for env_key, (field_name, parser) in _ENV_PARSERS.items():
        if env_key in env_map:
            raw_env_val = env_map[env_key]
            # 若环境变量显式提供但空串且针对可选路径/密钥，仍交由字段规范化处理
            if raw_env_val == "" and field_name in {
                "http_host",
                "http_port",
                "mcp_port",
                "db_path",
                "audit_ledger_path",
                "plugins_dir",
                "approval_timeout_s",
                "sensor_probe_timeout_s",
                "dnd_enabled",
                "disable_public_endpoints",
                "max_volume_pct",
                "card_rate_limit_per_min",
                "card_rate_window_s",
            }:
                raise ConfigError(f"环境变量 {env_key} 不能为空")
            merged[field_name] = parser(raw_env_val)

    if overrides:
        for key, value in overrides.items():
            if key == "extra_sections":
                if not isinstance(value, Mapping):
                    raise ConfigError("overrides.extra_sections 必须为映射")
                extra_sections.update(dict(value))
            elif key in _KNOWN_FIELDS or key == "config_file":
                merged[key] = (
                    _normalize_field_value(key, value) if key in _KNOWN_FIELDS else value
                )
            else:
                raise ConfigError(f"overrides 包含未知配置项: {key}")

    if extra_sections:
        merged["extra_sections"] = extra_sections

    try:
        cfg = HubConfig(**merged)
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败: {exc}") from exc

    # 若仅配置了 TLS 证书或私钥中的单一项，立即故障闭锁拒绝
    if (cfg.tls_cert_path is None) != (cfg.tls_key_path is None):
        raise ConfigError("tls_cert_path 与 tls_key_path 必须同时配置或同时留空")

    return cfg
