"""BotBod 字节小豆合规过渡适配器权威插件包。"""

from __future__ import annotations

from .adapter import ByteDanceXiaodouAdapter, XiaodouAdapter
from .config import (
    DEFAULT_DINGTALK_ALLOWED_HOSTS,
    DEFAULT_DINGTALK_BASE_URL,
    DEFAULT_FEISHU_ALLOWED_HOSTS,
    DEFAULT_FEISHU_BASE_URL,
    DingTalkConfig,
    FeishuConfig,
    OpenConnectorConfig,
    TransportMode,
    XiaodouConfig,
    validate_outbound_base_url,
)
from .dingtalk import DingTalkTransport
from .feishu import FeishuTransport
from .models import (
    CallbackParseOutcome,
    InboundEventKind,
    ParsedCallbackEvent,
    PendingApprovalRecord,
    TaskRecord,
    TransportApprovalResult,
    TransportSendResult,
)
from .redaction import (
    XIAODOU_EXTRA_SENSITIVE_KEYS,
    XIAODOU_SENSITIVE_KEYS,
    XiaodouRedactingFilter,
    build_sanitized_error,
    install_xiaodou_log_filter,
    redact_xiaodou_mapping,
    redact_xiaodou_text,
    register_xiaodou_log_secret,
)
from .transport import (
    OpenConnectorReservedTransport,
    XiaodouTransport,
    create_transport,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ByteDanceXiaodouAdapter",
    "CallbackParseOutcome",
    "DEFAULT_DINGTALK_ALLOWED_HOSTS",
    "DEFAULT_DINGTALK_BASE_URL",
    "DEFAULT_FEISHU_ALLOWED_HOSTS",
    "DEFAULT_FEISHU_BASE_URL",
    "DingTalkConfig",
    "DingTalkTransport",
    "FeishuConfig",
    "FeishuTransport",
    "InboundEventKind",
    "OpenConnectorConfig",
    "OpenConnectorReservedTransport",
    "ParsedCallbackEvent",
    "PendingApprovalRecord",
    "TaskRecord",
    "TransportApprovalResult",
    "TransportMode",
    "TransportSendResult",
    "XIAODOU_EXTRA_SENSITIVE_KEYS",
    "XIAODOU_SENSITIVE_KEYS",
    "XiaodouAdapter",
    "XiaodouConfig",
    "XiaodouRedactingFilter",
    "XiaodouTransport",
    "build_sanitized_error",
    "create_transport",
    "install_xiaodou_log_filter",
    "redact_xiaodou_mapping",
    "redact_xiaodou_text",
    "register_xiaodou_log_secret",
    "validate_outbound_base_url",
]
