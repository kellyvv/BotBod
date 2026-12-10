"""字节小豆适配器强类型配置模型与出站主机白名单校验。"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._sdk_compat import BOT_ID_PATTERN, AdapterError, AdapterErrorCode

DEFAULT_FEISHU_BASE_URL = "https://open.feishu.cn"
DEFAULT_DINGTALK_BASE_URL = "https://api.dingtalk.com"

DEFAULT_FEISHU_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"open.feishu.cn", "open.larksuite.com"}
)
DEFAULT_DINGTALK_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"api.dingtalk.com", "oapi.dingtalk.com"}
)

_LOOPBACK_V4 = ipaddress.IPv4Address("127.0.0.1")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")
_CGNAT_V4_NET = ipaddress.IPv4Network("100.64.0.0/10")
_FORBIDDEN_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)


def _normalize_host_entry(raw: str) -> str:
    stripped = raw.strip().lower()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    return stripped.rstrip(".")


def _is_forbidden_ip_address(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断 IP 是否属于云元数据、链路本地、私有内网或保留网段（精确本机回环除外）。"""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return True
    if ip_obj == _LOOPBACK_V4 or ip_obj == _LOOPBACK_V6:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_V4_NET:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_loopback
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or getattr(ip_obj, "is_site_local", False)
    )


def _is_local_test_stub_host(host: str) -> bool:
    """仅本机回环或显式约定的本地测试桩后缀允许明文 HTTP。"""
    return (
        host in {"127.0.0.1", "::1", "localhost"}
        or host.endswith(".local")
        or host.endswith(".test")
    )


class TransportMode(StrEnum):
    """合法外部通道传输模式枚举。"""

    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    OPEN_CONNECTOR = "open_connector"


def validate_outbound_base_url(
    base_url: str,
    *,
    default_hosts: frozenset[str],
    extra_allowed_hosts: Sequence[str] = (),
) -> str:
    """校验出站基础地址是否严格属于开放平台域名或显式放行测试桩主机。"""
    if not isinstance(base_url, str) or not base_url.strip():
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "出站平台基础地址不能为空",
            retryable=False,
        )

    cleaned = base_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").strip().lower()

    if not raw_host or parsed.username is not None or parsed.password is not None:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "出站平台地址格式非法或包含不安全的用户凭据段",
            retryable=False,
        )

    # 严格拒绝任何带有尾部根域点的主机写法，防止绕过域名后缀与黑名单校验
    if raw_host.endswith("."):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"出站目标主机 {raw_host} 禁止使用尾部点号形式",
            retryable=False,
        )

    host = raw_host.rstrip(".")
    if not host:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "出站平台地址主机名为空",
            retryable=False,
        )

    # 严格禁止任何查询串与锚点片段，防止凭据或路由参数注入
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            "出站平台基础地址禁止携带查询参数或锚点片段",
            retryable=False,
        )

    # 阻断带区域标识的链路本地 IPv6、内部域名及云元数据主机别名
    if "%" in host or host in _FORBIDDEN_METADATA_HOSTS or host.endswith(".internal"):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"出站目标主机 {host} 属于禁止访问的内部或元数据地址",
            retryable=False,
        )

    # 拦截十进制整数、十六进制、八进制及简写形式的非标准 IPv4 写法（即使列入白名单也拒绝）
    try:
        socket.inet_aton(host)
        is_aton_ipv4 = True
    except OSError:
        is_aton_ipv4 = False

    if is_aton_ipv4:
        try:
            ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                f"出站目标主机 {host} 使用了非标准进制或简写 IP 格式，已被强制阻断",
                retryable=False,
            ) from exc

    # 解析主机名若为 IP 地址，严禁任何云元数据、链路本地或私有保留网段（即使列入 allowed_hosts）
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and _is_forbidden_ip_address(ip_obj):
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"出站目标 IP {host} 属于私有/链路本地/云元数据禁区，已被强制阻断",
            retryable=False,
        )

    normalized_extra = frozenset(
        norm
        for item in extra_allowed_hosts
        if item and item.strip() and (norm := _normalize_host_entry(item))
    )
    normalized_defaults = frozenset(_normalize_host_entry(item) for item in default_hosts)
    all_allowed = normalized_defaults | normalized_extra

    if host not in all_allowed:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"出站目标主机 {host} 未列入开放平台白名单",
            retryable=False,
        )

    # 默认开放平台域名与一般自定义域名强制 HTTPS；明文 HTTP 仅限显式列明的本机回环/测试桩
    if host in normalized_defaults:
        if scheme != "https":
            raise AdapterError(
                AdapterErrorCode.PERMISSION_DENIED,
                f"开放平台官方域名 {host} 必须使用 https 协议",
                retryable=False,
            )
    elif scheme == "https":
        pass
    elif scheme == "http" and _is_local_test_stub_host(host):
        pass
    else:
        raise AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"出站地址 {host} 使用了不受允许的明文或非法协议 {scheme}",
            retryable=False,
        )

    return cleaned


class FeishuConfig(BaseModel):
    """飞书开放平台合法过渡通道配置。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str = DEFAULT_FEISHU_BASE_URL
    app_id: str | None = None
    app_secret: str | None = Field(default=None, repr=False)
    chat_id: str | None = None
    receive_id_type: str = "chat_id"
    verification_token: str | None = Field(default=None, repr=False)
    encrypt_key: str | None = Field(default=None, repr=False)
    access_token: str | None = Field(default=None, repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    allowed_hosts: list[str] = Field(default_factory=list)

    def is_configured(self) -> bool:
        """判断是否已配置足够发起飞书开放接口调用的凭据。"""
        has_app_creds = bool(
            self.app_id and self.app_id.strip() and self.app_secret and self.app_secret.strip()
        )
        has_static_token = bool(self.access_token and self.access_token.strip())
        return has_app_creds or has_static_token

    def collect_secrets(self) -> tuple[str, ...]:
        """提取内存中全部飞书敏感凭据字符串供脱敏过滤器屏蔽。"""
        candidates = (
            self.app_secret,
            self.verification_token,
            self.encrypt_key,
            self.access_token,
            self.refresh_token,
        )
        return tuple(v for v in candidates if isinstance(v, str) and v)


class DingTalkConfig(BaseModel):
    """钉钉开放平台合法过渡通道配置。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str = DEFAULT_DINGTALK_BASE_URL
    app_key: str | None = None
    app_secret: str | None = Field(default=None, repr=False)
    robot_code: str | None = None
    open_conversation_id: str | None = None
    signing_secret: str | None = Field(default=None, repr=False)
    verification_token: str | None = Field(default=None, repr=False)
    access_token: str | None = Field(default=None, repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    robot_secret: str | None = Field(default=None, repr=False)
    corp_secret: str | None = Field(default=None, repr=False)
    allowed_hosts: list[str] = Field(default_factory=list)

    def is_configured(self) -> bool:
        """判断是否已配置足够发起钉钉开放接口调用的凭据。"""
        has_app_creds = bool(
            self.app_key and self.app_key.strip() and self.app_secret and self.app_secret.strip()
        )
        has_static_token = bool(self.access_token and self.access_token.strip())
        return has_app_creds or has_static_token

    def collect_secrets(self) -> tuple[str, ...]:
        """提取内存中全部钉钉敏感凭据字符串供脱敏过滤器屏蔽。"""
        candidates = (
            self.app_key,
            self.app_secret,
            self.signing_secret,
            self.verification_token,
            self.access_token,
            self.refresh_token,
            self.robot_secret,
            self.corp_secret,
        )
        return tuple(v for v in candidates if isinstance(v, str) and v)


class OpenConnectorConfig(BaseModel):
    """未来官方开放连接器预留配置。"""

    model_config = ConfigDict(extra="forbid")

    endpoint_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = Field(default=None, repr=False)
    access_token: str | None = Field(default=None, repr=False)
    refresh_token: str | None = Field(default=None, repr=False)
    allowed_hosts: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_endpoint_url(self) -> OpenConnectorConfig:
        if self.endpoint_url is not None:
            if self.endpoint_url == "":
                self.endpoint_url = None
            else:
                self.endpoint_url = validate_outbound_base_url(
                    self.endpoint_url,
                    default_hosts=frozenset(),
                    extra_allowed_hosts=self.allowed_hosts,
                )
        return self

    def collect_secrets(self) -> tuple[str, ...]:
        candidates = (self.client_secret, self.access_token, self.refresh_token)
        return tuple(v for v in candidates if isinstance(v, str) and v)


class XiaodouConfig(BaseModel):
    """字节小豆适配器顶层配置模型。"""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(default="bytedance-xiaodou", pattern=BOT_ID_PATTERN)
    transport_mode: TransportMode = TransportMode.FEISHU
    max_device_text_bytes: int = Field(default=2048, ge=128, le=32768)
    timeout_s: float = Field(default=10.0, ge=0.5, le=60.0)
    timestamp_tolerance_seconds: int = Field(default=300, ge=0, le=3600)
    dedup_ttl_seconds: float = Field(default=300.0, ge=1.0, le=86400.0)
    allowed_hosts: list[str] = Field(default_factory=list)
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)
    dingtalk: DingTalkConfig = Field(default_factory=DingTalkConfig)
    open_connector: OpenConnectorConfig = Field(default_factory=OpenConnectorConfig)

    @model_validator(mode="before")
    @classmethod
    def _propagate_allowed_hosts_to_open_connector(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        top_allowed = data.get("allowed_hosts")
        raw_oc = data.get("open_connector")
        if isinstance(top_allowed, Sequence) and not isinstance(top_allowed, (str, bytes)):
            if isinstance(raw_oc, Mapping):
                copied = dict(data)
                oc_copy = dict(raw_oc)
                existing_oc_hosts = oc_copy.get("allowed_hosts") or []
                if isinstance(existing_oc_hosts, Sequence) and not isinstance(
                    existing_oc_hosts, (str, bytes)
                ):
                    oc_copy["allowed_hosts"] = [*existing_oc_hosts, *top_allowed]
                copied["open_connector"] = oc_copy
                return copied
        return data

    def collect_all_secrets(self) -> tuple[str, ...]:
        """汇总所有通道配置内的敏感凭据值。"""
        return (
            self.feishu.collect_secrets()
            + self.dingtalk.collect_secrets()
            + self.open_connector.collect_secrets()
        )


__all__ = [
    "DEFAULT_DINGTALK_ALLOWED_HOSTS",
    "DEFAULT_DINGTALK_BASE_URL",
    "DEFAULT_FEISHU_ALLOWED_HOSTS",
    "DEFAULT_FEISHU_BASE_URL",
    "DingTalkConfig",
    "FeishuConfig",
    "OpenConnectorConfig",
    "TransportMode",
    "XiaodouConfig",
    "validate_outbound_base_url",
]
