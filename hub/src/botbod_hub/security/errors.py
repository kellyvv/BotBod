"""BotBod 安全底座统一错误模型与 MCP 标准错误映射。"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class McpStandardErrorCode(StrEnum):
    """对齐 spec/mcp-physical/v1/error.schema.json 的 14 项冻结枚举。"""

    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN_SCOPE = "FORBIDDEN_SCOPE"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    DND_ACTIVE = "DND_ACTIVE"
    RATE_LIMITED = "RATE_LIMITED"
    CAMERA_DISABLED = "CAMERA_DISABLED"
    MIC_REMOTE_ACTIVATION_FORBIDDEN = "MIC_REMOTE_ACTIVATION_FORBIDDEN"
    SENSOR_UNSUPPORTED = "SENSOR_UNSUPPORTED"
    APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
    APPROVAL_REJECTED = "APPROVAL_REJECTED"
    AUDIT_LEDGER_FAILURE = "AUDIT_LEDGER_FAILURE"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    FAIL_CLOSED_INTERNAL_ERROR = "FAIL_CLOSED_INTERNAL_ERROR"


class InternalSecurityErrorCode(StrEnum):
    """中枢内部保留的细粒度安全异常码。"""

    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN_SCOPE = "FORBIDDEN_SCOPE"
    POLICY_DENIED = "POLICY_DENIED"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    DND_ACTIVE = "DND_ACTIVE"
    RATE_LIMITED = "RATE_LIMITED"
    CAMERA_UNAUTHORIZED = "CAMERA_UNAUTHORIZED"
    CAMERA_DISABLED = "CAMERA_DISABLED"
    MIC_REMOTE_ACTIVATION_FORBIDDEN = "MIC_REMOTE_ACTIVATION_FORBIDDEN"
    SENSOR_UNSUPPORTED = "SENSOR_UNSUPPORTED"
    REPLAY_DETECTED = "REPLAY_DETECTED"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
    APPROVAL_REJECTED = "APPROVAL_REJECTED"
    APPROVAL_CANCELLED = "APPROVAL_CANCELLED"
    APPROVAL_NODE_MISMATCH = "APPROVAL_NODE_MISMATCH"
    APPROVAL_ALREADY_RESOLVED = "APPROVAL_ALREADY_RESOLVED"
    APPROVAL_NOT_FOUND = "APPROVAL_NOT_FOUND"
    INVALID_TIMEOUT = "INVALID_TIMEOUT"
    AUDIT_LEDGER_FAILURE = "AUDIT_LEDGER_FAILURE"
    FAIL_CLOSED_INTERNAL_ERROR = "FAIL_CLOSED_INTERNAL_ERROR"


# 内部细粒度错误码 -> (MCP 标准错误码, 是否故障闭锁, 是否可重试, 建议 HTTP 状态码)
INTERNAL_TO_MCP_ERROR_MAP: dict[
    InternalSecurityErrorCode, tuple[McpStandardErrorCode, bool, bool, int]
] = {
    InternalSecurityErrorCode.UNAUTHORIZED: (
        McpStandardErrorCode.UNAUTHORIZED,
        True,
        False,
        401,
    ),
    InternalSecurityErrorCode.FORBIDDEN_SCOPE: (
        McpStandardErrorCode.FORBIDDEN_SCOPE,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.POLICY_DENIED: (
        McpStandardErrorCode.FORBIDDEN_SCOPE,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.DEVICE_OFFLINE: (
        McpStandardErrorCode.DEVICE_OFFLINE,
        True,
        True,
        503,
    ),
    InternalSecurityErrorCode.DEVICE_NOT_FOUND: (
        McpStandardErrorCode.DEVICE_NOT_FOUND,
        True,
        False,
        404,
    ),
    InternalSecurityErrorCode.DND_ACTIVE: (
        McpStandardErrorCode.DND_ACTIVE,
        True,
        True,
        429,
    ),
    InternalSecurityErrorCode.RATE_LIMITED: (
        McpStandardErrorCode.RATE_LIMITED,
        True,
        True,
        429,
    ),
    InternalSecurityErrorCode.CAMERA_UNAUTHORIZED: (
        McpStandardErrorCode.CAMERA_DISABLED,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.CAMERA_DISABLED: (
        McpStandardErrorCode.CAMERA_DISABLED,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN: (
        McpStandardErrorCode.MIC_REMOTE_ACTIVATION_FORBIDDEN,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.SENSOR_UNSUPPORTED: (
        McpStandardErrorCode.SENSOR_UNSUPPORTED,
        True,
        False,
        422,
    ),
    InternalSecurityErrorCode.REPLAY_DETECTED: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        409,
    ),
    InternalSecurityErrorCode.POLICY_BLOCKED: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.APPROVAL_TIMEOUT: (
        McpStandardErrorCode.APPROVAL_TIMEOUT,
        True,
        True,
        408,
    ),
    InternalSecurityErrorCode.APPROVAL_REJECTED: (
        McpStandardErrorCode.APPROVAL_REJECTED,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.APPROVAL_CANCELLED: (
        McpStandardErrorCode.APPROVAL_REJECTED,
        True,
        False,
        409,
    ),
    InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        403,
    ),
    InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        409,
    ),
    InternalSecurityErrorCode.APPROVAL_NOT_FOUND: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        404,
    ),
    InternalSecurityErrorCode.INVALID_TIMEOUT: (
        McpStandardErrorCode.POLICY_BLOCKED,
        True,
        False,
        422,
    ),
    InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE: (
        McpStandardErrorCode.AUDIT_LEDGER_FAILURE,
        True,
        False,
        500,
    ),
    InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR: (
        McpStandardErrorCode.FAIL_CLOSED_INTERNAL_ERROR,
        True,
        False,
        500,
    ),
}


def map_internal_error(
    internal_code: InternalSecurityErrorCode | str,
) -> tuple[McpStandardErrorCode, bool, bool, int]:
    """将内部细粒度错误码确定性映射为 MCP 标准错误元组。"""
    if isinstance(internal_code, InternalSecurityErrorCode):
        resolved = internal_code
    else:
        try:
            resolved = InternalSecurityErrorCode(str(internal_code))
        except ValueError:
            resolved = InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR
    return INTERNAL_TO_MCP_ERROR_MAP[resolved]


class McpErrorPayload(BaseModel):
    """严格对齐 error.schema.json 的标准化错误载荷。"""

    model_config = ConfigDict(extra="forbid")

    code: McpStandardErrorCode
    message: str = Field(min_length=1, max_length=512)
    fail_closed: bool
    retryable: bool
    node_id: str | None = Field(default=None, min_length=1, max_length=128)
    audit_entry_hash: str | None = None

    @field_validator("audit_entry_hash")
    @classmethod
    def _validate_hash(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_HEX_RE.fullmatch(value):
            raise ValueError("audit_entry_hash 必须为 64 位小写十六进制字符串")
        return value


class SecurityPolicyError(Exception):
    """中枢安全策略、防重放、物理审批与审计账本统一异常。"""

    def __init__(
        self,
        internal_code: InternalSecurityErrorCode | str,
        message: str,
        *,
        node_id: str | None = None,
        audit_entry_hash: str | None = None,
        retryable: bool | None = None,
        fail_closed: bool | None = None,
    ) -> None:
        if isinstance(internal_code, InternalSecurityErrorCode):
            resolved = internal_code
        else:
            try:
                resolved = InternalSecurityErrorCode(str(internal_code))
            except ValueError:
                resolved = InternalSecurityErrorCode.FAIL_CLOSED_INTERNAL_ERROR

        mcp_code, default_fail_closed, default_retryable, http_status = (
            INTERNAL_TO_MCP_ERROR_MAP[resolved]
        )
        self.internal_code: InternalSecurityErrorCode = resolved
        self.mcp_code: McpStandardErrorCode = mcp_code
        self.fail_closed: bool = (
            default_fail_closed if fail_closed is None else bool(fail_closed)
        )
        self.retryable: bool = default_retryable if retryable is None else bool(retryable)
        self.http_status: int = http_status
        self.node_id: str | None = (
            node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        )
        self.audit_entry_hash: str | None = (
            audit_entry_hash
            if isinstance(audit_entry_hash, str) and _SHA256_HEX_RE.fullmatch(audit_entry_hash)
            else None
        )
        clean_msg = (message or "").strip() or str(resolved)
        self.message: str = clean_msg
        super().__init__(f"[{resolved}] {clean_msg}")

    def to_mcp_error(self) -> dict[str, Any]:
        """导出符合 error.schema.json 的序列化错误字典，并在 message 中保留细粒度前缀。"""
        prefix = f"[{self.internal_code}] "
        body = self.message if self.message.startswith(prefix) else f"{prefix}{self.message}"
        if len(body) > 512:
            body = body[:509] + "..."

        payload_kwargs: dict[str, Any] = {
            "code": self.mcp_code,
            "message": body,
            "fail_closed": self.fail_closed,
            "retryable": self.retryable,
        }
        if self.node_id is not None:
            payload_kwargs["node_id"] = self.node_id[:128]
        if self.audit_entry_hash is not None:
            payload_kwargs["audit_entry_hash"] = self.audit_entry_hash

        payload = McpErrorPayload(**payload_kwargs)
        return payload.model_dump(mode="json", exclude_none=True)


class AuditLedgerError(SecurityPolicyError):
    """防篡改审计账本读取、追加、回滚或一致性校验失败异常。"""

    def __init__(
        self,
        message: str,
        *,
        node_id: str | None = None,
        audit_entry_hash: str | None = None,
    ) -> None:
        super().__init__(
            InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE,
            message,
            node_id=node_id,
            audit_entry_hash=audit_entry_hash,
            retryable=False,
            fail_closed=True,
        )
