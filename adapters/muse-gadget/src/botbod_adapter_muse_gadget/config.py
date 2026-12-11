"""Meta MUSE 适配器配置解析、凭证整包导入与端点白名单校验。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from ._sdk_compat import AdapterErrorCode
from .errors import make_muse_error, sanitize_muse_text

BOT_ID = "muse-gadget"
DEFAULT_API_URL_V2 = "https://api.muse.ai"
DEFAULT_NOISE_HOST = "hatch.metaaivm.com"
DEFAULT_STATE_REL_PATH = Path(".botbod") / "adapters" / "muse-gadget" / "credentials.json"

_OFFICIAL_API_HOSTS = frozenset({"api.muse.ai"})
_OFFICIAL_NOISE_HOSTS = frozenset({"hatch.metaaivm.com"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{3,64}$")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)
_MAC_HEX_RE = re.compile(r"[0-9a-fA-F]{2}")


def is_loopback_host(host: str | None) -> bool:
    """判断给定主机名是否为本机回环地址。"""
    if not host:
        return False
    cleaned = host.strip().lower().strip("[]").rstrip(".")
    if cleaned in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def is_loopback_url(url: str | None) -> bool:
    """判断 URL 目标主机是否为本机回环地址。"""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return is_loopback_host(parsed.hostname)


def derive_node_id_from_device_id(device_id: str | None) -> str | None:
    """按 MUSE DeviceIdentity 规则由 hatch-link:<mac> 推导默认 homelink-<6位> 节点号。"""
    if not device_id:
        return None
    text = device_id.strip()
    if text.startswith("homelink-") and _NODE_ID_RE.match(text):
        return text
    if ":" not in text:
        return None
    body = text.split(":", 1)[1] if text.lower().startswith("hatch-link:") else text
    hex_digits = "".join(_MAC_HEX_RE.findall(body)).lower()
    if len(hex_digits) >= 6:
        return f"homelink-{hex_digits[-6:]}"
    return None


def parse_credentials_json(raw: str) -> dict[str, str]:
    """解析整包粘贴的凭证 JSON，自动剥离代码围栏并兼容蛇形/驼峰键名。"""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    text = raw.strip()
    fence_match = _CODE_FENCE_RE.match(text)
    if fence_match:
        text = fence_match.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"credentials_json 不是合法的 JSON 对象: {exc.msg}",
            secrets=(raw,),
        ) from exc
    if not isinstance(parsed, dict):
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "credentials_json 顶层必须为 JSON 对象",
            secrets=(raw,),
        )

    # 兼容外层 payload 包装
    source = parsed.get("payload") if isinstance(parsed.get("payload"), dict) else parsed

    key_aliases: dict[str, tuple[str, ...]] = {
        "access_token": ("access_token", "accessToken"),
        "refresh_token": ("refresh_token", "refreshToken"),
        "node_id": ("node_id", "nodeId"),
        "device_id": ("device_id", "deviceId"),
        "api_url_v2": ("api_url_v2", "apiUrlV2"),
        "noise_host": ("noise_host", "noiseHost"),
        "sdk_token": ("sdk_token", "sdkToken"),
    }
    extracted: dict[str, str] = {}
    for canonical, aliases in key_aliases.items():
        for alias in aliases:
            val = source.get(alias)
            if isinstance(val, str) and val.strip():
                extracted[canonical] = val.strip()
                break

    if not extracted.get("node_id") and extracted.get("device_id"):
        derived = derive_node_id_from_device_id(extracted["device_id"])
        if derived:
            extracted["node_id"] = derived
    return extracted


def validate_api_url(url: str, *, allow_custom_endpoints: bool) -> str:
    """校验账号控制面端点，默认仅放行官方白名单与回环地址，严禁内嵌凭据。"""
    cleaned = url.strip().rstrip("/")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "api_url_v2 格式非法，无法解析地址或端口",
            cause=exc,
        ) from exc
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "api_url_v2 格式非法，必须提供完整的 http/https 地址",
        )
    if parsed.username is not None or parsed.password is not None:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "api_url_v2 禁止内嵌用户名或密码",
        )
    if parsed.query or parsed.fragment:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "api_url_v2 禁止包含查询参数或锚点片段",
        )
    host = parsed.hostname.lower().rstrip(".")
    loopback = is_loopback_host(host)
    if not loopback:
        if parsed.scheme != "https":
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "非本机回环的 api_url_v2 必须使用 https 协议",
            )
        if not allow_custom_endpoints:
            if (
                host not in _OFFICIAL_API_HOSTS
                or (port is not None and port != 443)
                or parsed.path not in {"", "/"}
            ):
                raise make_muse_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    (
                        f"api_url_v2 主机 {host} 不在官方白名单内或包含非标准端口/路径；"
                        "如需自定义请开启 allow_custom_endpoints"
                    ),
                )
    return cleaned


def validate_noise_host(noise_host: str, *, allow_custom_endpoints: bool) -> str:
    """校验 Noise WebSocket 网关主机名，防止凭证通过明文协议或非受控端口/域名外泄。"""
    cleaned = noise_host.strip()
    if not cleaned:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_host 不能为空",
        )
    # 兼容传入 host 或 host:port（如回环测试 127.0.0.1:18443）
    has_scheme = "://" in cleaned
    probe = cleaned if has_scheme else f"wss://{cleaned}"
    try:
        parsed = urlsplit(probe)
        port = parsed.port
    except ValueError as exc:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_host 格式非法，无法解析主机或端口",
            cause=exc,
        ) from exc
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_host 格式非法或包含禁止的认证信息/路径参数",
        )
    if has_scheme and parsed.scheme not in {"wss", "ws"}:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_host 仅支持裸主机名或 ws://、wss:// 协议",
        )
    host = parsed.hostname.lower().rstrip(".")
    loopback = is_loopback_host(host)
    if not loopback:
        if parsed.scheme != "wss":
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "非本机回环的 noise_host 严禁使用明文 ws:// 协议",
            )
        if not allow_custom_endpoints:
            if host not in _OFFICIAL_NOISE_HOSTS or (port is not None and port != 443):
                raise make_muse_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    (
                        f"noise_host 主机 {host} 不在官方白名单内或端口非 443；"
                        "如需自定义请开启 allow_custom_endpoints"
                    ),
                )
    return cleaned


def validate_ws_override_url(ws_url: str, *, allow_custom_endpoints: bool) -> str:
    """校验可选的 WebSocket 完整覆盖地址。"""
    cleaned = ws_url.strip()
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_ws_url_override 格式非法，无法解析地址或端口",
            cause=exc,
        ) from exc
    if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_ws_url_override 必须为合法的 ws:// 或 wss:// 地址",
        )
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "noise_ws_url_override 禁止内嵌用户名、密码或锚点片段",
        )
    host = parsed.hostname.lower().rstrip(".")
    if not is_loopback_host(host):
        if parsed.scheme != "wss":
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "非本机回环的 noise_ws_url_override 必须使用 wss:// 协议",
            )
        if not allow_custom_endpoints:
            if host not in _OFFICIAL_NOISE_HOSTS or (port is not None and port != 443):
                raise make_muse_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    f"noise_ws_url_override 主机 {host} 不在官方白名单内或端口非 443",
                )
    return cleaned


class MuseGadgetConfig(BaseModel):
    """Meta MUSE 北向适配器强类型配置模型。"""

    model_config = ConfigDict(extra="ignore")

    credentials_json: str = ""
    access_token: str = ""
    refresh_token: str = ""
    node_id: str = ""
    voice_replies_enabled: bool = True
    device_display_name: str = Field(default="BotBod Terminal", min_length=1, max_length=64)
    device_id: str = ""
    sdk_token: str = ""
    api_url_v2: str = DEFAULT_API_URL_V2
    noise_host: str = DEFAULT_NOISE_HOST
    noise_ws_url_override: str = ""
    allow_custom_endpoints: bool = False
    credentials_state_path: str = ""
    credentials_import_file: str = ""
    connect_timeout_s: float = Field(default=20.0, ge=1.0, le=60.0)
    request_timeout_s: float = Field(default=30.0, ge=2.0, le=120.0)
    control_keepalive_interval_s: float = Field(default=15.0, ge=5.0, le=19.0)
    max_image_bytes: int = Field(default=180_000, ge=1024, le=180_000)
    max_voice_note_bytes: int = Field(default=2_097_152, ge=4096, le=2_097_152)
    voice_half_duplex_gate: bool = True
    trust_env: bool | None = None

    # 运行时元信息：区分是否显式配置了纯 CLI 文件路径或导入文件
    explicit_state_path_provided: bool = False
    explicit_import_file_provided: bool = False

    def resolved_state_path(self) -> Path:
        """返回轮转凭证状态文件最终路径。"""
        if self.credentials_state_path.strip():
            return Path(self.credentials_state_path.strip()).expanduser()
        return Path.home() / DEFAULT_STATE_REL_PATH

    def should_trust_env(self) -> bool:
        """确定 HTTP/WS 客户端是否继承系统代理环境变量（回环地址默认强制直连）。"""
        if self.trust_env is not None:
            return bool(self.trust_env)
        if is_loopback_url(self.api_url_v2):
            return False
        if self.noise_ws_url_override and is_loopback_url(self.noise_ws_url_override):
            return False
        probe = self.noise_host if "://" in self.noise_host else f"wss://{self.noise_host}"
        return not is_loopback_url(probe)

    def build_noise_ws_url(self, vm_id: str, *, app_id: str | None = None) -> str:
        """构造 Noise XX WebSocket 目标地址（对查询参数做严格 URL 编码）。"""
        safe_vm_id = quote(vm_id, safe="")
        safe_app_id = quote(app_id, safe="") if app_id else None
        if self.noise_ws_url_override:
            base = self.noise_ws_url_override
            sep = "&" if "?" in base else "?"
            url = f"{base}{sep}vm_id={safe_vm_id}"
            if safe_app_id:
                url = f"{url}&app_id={safe_app_id}"
            return url

        host_text = self.noise_host.strip()
        if "://" in host_text:
            base = host_text.rstrip("/")
        else:
            parsed = urlsplit(f"wss://{host_text}")
            scheme = "ws" if is_loopback_host(parsed.hostname) else "wss"
            base = f"{scheme}://{host_text.rstrip('/')}"
        url = f"{base}/v1/noise?vm_id={safe_vm_id}"
        if safe_app_id:
            url = f"{url}&app_id={safe_app_id}"
        return url

    def secret_values(self) -> tuple[str, ...]:
        """返回当前配置中所有敏感秘密字面量供双层脱敏使用。"""
        return tuple(
            v
            for v in (
                self.access_token,
                self.refresh_token,
                self.sdk_token,
                self.credentials_json,
            )
            if v
        )

    def sanitize_text(self, text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
        """使用当前配置密钥与通用规则对任意日志/错误文本脱敏。"""
        return sanitize_muse_text(text, secrets=(*self.secret_values(), *extra_secrets))

    def safe_summary(self) -> dict[str, Any]:
        """返回零秘密明文的配置脱敏摘要。"""
        return {
            "node_id": self.node_id,
            "device_id": self.device_id,
            "device_display_name": self.device_display_name,
            "voice_replies_enabled": self.voice_replies_enabled,
            "api_url_v2": self.api_url_v2,
            "noise_host": self.noise_host,
            "allow_custom_endpoints": self.allow_custom_endpoints,
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
            "has_sdk_token": bool(self.sdk_token),
            "credentials_state_path": str(self.resolved_state_path()),
        }

    def __repr__(self) -> str:
        return f"MuseGadgetConfig({self.safe_summary()!r})"

    @classmethod
    def from_mapping(
        cls,
        config: Mapping[str, Any] | MuseGadgetConfig | None = None,
        **kwargs: Any,
    ) -> MuseGadgetConfig:
        """融合字典配置、整包 credentials_json、导入文件与环境变量并校验白名单。"""
        if isinstance(config, cls) and not kwargs:
            return config

        raw: dict[str, Any] = {}
        if isinstance(config, cls):
            raw.update(config.model_dump())
        elif isinstance(config, Mapping):
            raw.update(dict(config))
        raw.update(kwargs)

        # 过滤空字符串以免覆盖默认值或触发校验误报
        explicit_state_path = bool(str(raw.get("credentials_state_path") or "").strip())
        import_file_val = str(
            raw.get("credentials_import_file")
            or os.environ.get("BOTBOD_MUSE_CREDENTIALS_FILE")
            or ""
        ).strip()
        explicit_import_file = bool(import_file_val)

        merged: dict[str, Any] = {
            k: v
            for k, v in raw.items()
            if v is not None and not (isinstance(v, str) and not v.strip() and k in {
                "api_url_v2",
                "noise_host",
                "device_display_name",
            })
        }
        if import_file_val:
            merged["credentials_import_file"] = import_file_val

        # 解析 credentials_json（如提供）并优先填充单项字段
        creds_json_str = str(merged.get("credentials_json") or "").strip()
        if creds_json_str:
            parsed_bundle = parse_credentials_json(creds_json_str)
            for key, val in parsed_bundle.items():
                merged[key] = val

        # 若未提供 node_id 但提供了 device_id，则尝试推导
        if not str(merged.get("node_id") or "").strip() and str(
            merged.get("device_id") or ""
        ).strip():
            derived = derive_node_id_from_device_id(str(merged["device_id"]))
            if derived:
                merged["node_id"] = derived

        # 清理可空字符串的空白
        for str_key in (
            "access_token",
            "refresh_token",
            "node_id",
            "device_id",
            "sdk_token",
            "noise_ws_url_override",
            "credentials_state_path",
            "credentials_import_file",
            "credentials_json",
        ):
            if str_key in merged and isinstance(merged[str_key], str):
                merged[str_key] = merged[str_key].strip()

        if merged.get("node_id") and not _NODE_ID_RE.match(str(merged["node_id"])):
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "node_id 格式非法，须为 3..64 位字母数字及 . _ : - 组合",
            )

        merged["explicit_state_path_provided"] = explicit_state_path
        merged["explicit_import_file_provided"] = explicit_import_file

        try:
            cfg = cls.model_validate(merged)
        except Exception as exc:  # noqa: BLE001
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"MUSE 适配器配置参数校验失败: {exc}",
                secrets=(
                    str(merged.get("access_token") or ""),
                    str(merged.get("refresh_token") or ""),
                    str(merged.get("sdk_token") or ""),
                    creds_json_str,
                ),
            ) from exc

        cfg.api_url_v2 = validate_api_url(
            cfg.api_url_v2, allow_custom_endpoints=cfg.allow_custom_endpoints
        )
        cfg.noise_host = validate_noise_host(
            cfg.noise_host, allow_custom_endpoints=cfg.allow_custom_endpoints
        )
        if cfg.noise_ws_url_override:
            cfg.noise_ws_url_override = validate_ws_override_url(
                cfg.noise_ws_url_override, allow_custom_endpoints=cfg.allow_custom_endpoints
            )
        return cfg


__all__ = [
    "BOT_ID",
    "DEFAULT_API_URL_V2",
    "DEFAULT_NOISE_HOST",
    "MuseGadgetConfig",
    "derive_node_id_from_device_id",
    "is_loopback_host",
    "is_loopback_url",
    "parse_credentials_json",
    "validate_api_url",
    "validate_noise_host",
    "validate_ws_override_url",
]
