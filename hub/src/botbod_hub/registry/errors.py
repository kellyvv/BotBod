"""BotBod 设备注册表与三层隧道统一异常定义及安全错误映射。"""

from __future__ import annotations

from enum import StrEnum

from botbod_hub.security.errors import InternalSecurityErrorCode, SecurityPolicyError


class RegistryErrorCode(StrEnum):
    """设备能力注册表与隧道元数据细粒度错误码。"""

    INVALID_NODE_ID = "INVALID_NODE_ID"
    INVALID_DISPLAY_NAME = "INVALID_DISPLAY_NAME"
    INVALID_MODEL_ID = "INVALID_MODEL_ID"
    INVALID_MODEL_NAME = "INVALID_MODEL_NAME"
    INVALID_DEVICE_FAMILY = "INVALID_DEVICE_FAMILY"
    INVALID_PLATFORM = "INVALID_PLATFORM"
    INVALID_FIRMWARE_VERSION = "INVALID_FIRMWARE_VERSION"
    INVALID_BOT_ID = "INVALID_BOT_ID"
    INVALID_BATTERY_PCT = "INVALID_BATTERY_PCT"
    INVALID_GUIDE = "INVALID_GUIDE"
    GUIDE_TOO_LARGE = "GUIDE_TOO_LARGE"
    INVALID_COMMANDS = "INVALID_COMMANDS"
    INVALID_CAPABILITIES = "INVALID_CAPABILITIES"
    INVALID_TUNNEL_CONFIG = "INVALID_TUNNEL_CONFIG"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    POLICY_DENIED = "POLICY_DENIED"
    TUNNEL_NOT_READY = "TUNNEL_NOT_READY"
    TUNNEL_SESSION_INVALID = "TUNNEL_SESSION_INVALID"
    TUNNEL_FRAME_ERROR = "TUNNEL_FRAME_ERROR"
    TUNNEL_PACKET_REJECTED = "TUNNEL_PACKET_REJECTED"
    REGISTRY_STORAGE_ERROR = "REGISTRY_STORAGE_ERROR"


_TO_SECURITY_ERROR_MAP: dict[RegistryErrorCode, InternalSecurityErrorCode] = {
    RegistryErrorCode.DEVICE_NOT_FOUND: InternalSecurityErrorCode.DEVICE_NOT_FOUND,
    RegistryErrorCode.DEVICE_OFFLINE: InternalSecurityErrorCode.DEVICE_OFFLINE,
    RegistryErrorCode.POLICY_DENIED: InternalSecurityErrorCode.POLICY_DENIED,
    RegistryErrorCode.REGISTRY_STORAGE_ERROR: InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
}


class RegistryError(Exception):
    """设备注册表与隧道校验统一异常基类。"""

    def __init__(
        self,
        code: RegistryErrorCode | str,
        message: str,
        *,
        field: str | None = None,
        node_id: str | None = None,
    ) -> None:
        if isinstance(code, RegistryErrorCode):
            resolved = code
        else:
            try:
                resolved = RegistryErrorCode(str(code))
            except ValueError:
                resolved = RegistryErrorCode.REGISTRY_STORAGE_ERROR

        self.code: RegistryErrorCode = resolved
        clean_msg = (message or "").strip() or str(resolved)
        self.message: str = clean_msg
        self.field: str | None = (
            field.strip() if isinstance(field, str) and field.strip() else None
        )
        self.node_id: str | None = (
            node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        )
        super().__init__(f"[{resolved}] {clean_msg}")

    def to_security_error(self) -> SecurityPolicyError:
        """确定性转换为中枢安全底座 SecurityPolicyError 以便映射至 MCP 标准错误码。"""
        internal_code = _TO_SECURITY_ERROR_MAP.get(
            self.code, InternalSecurityErrorCode.POLICY_BLOCKED
        )
        return SecurityPolicyError(
            internal_code,
            f"[{self.code}] {self.message}",
            node_id=self.node_id,
        )

    def to_link_error(self) -> dict[str, str]:
        """转换为终端注册错误响应对象。"""
        return {
            "code": str(self.code),
            "message": self.message,
        }


class RegistryValidationError(RegistryError):
    """设备注册或引导文本字段边界校验失败异常。"""


class TunnelFrameError(RegistryError):
    """Home Link 三层隧道批量帧或数据包格式/地址校验失败异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: RegistryErrorCode = RegistryErrorCode.TUNNEL_FRAME_ERROR,
        field: str | None = None,
        node_id: str | None = None,
    ) -> None:
        super().__init__(code, message, field=field, node_id=node_id)
