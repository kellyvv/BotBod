"""BotBod OpenAI Dots 适配器插件包公开导出入口。"""

from __future__ import annotations

from ._sdk_compat import botbod_adapter_sdk
from .adapter import OpenAIDotsAdapter, OpenAiDotsAdapter, create_adapter
from .config import DotsConfig, OpenAIDotsConfig
from .slack_transport import (
    SlackBridgeTransport,
    SlackDotsTransport,
    extract_slack_attachments_text,
    extract_slack_blocks_text,
    extract_slack_message_text,
    map_slack_api_error,
    normalize_slack_endpoint,
)
from .transport import (
    DotsTransport,
    NativeDotsTransport,
    TransportCallbackAction,
    TransportCallbackResult,
    TransportMessageResult,
    TransportSendRequest,
    TransportThreadMessage,
    create_dots_transport,
    list_dots_transports,
    register_dots_transport,
    unregister_dots_transport,
)

__version__ = "0.1.0"
SDK_VERSION = getattr(botbod_adapter_sdk, "__version__", "0.1.0")

__all__ = [
    "DotsConfig",
    "DotsTransport",
    "NativeDotsTransport",
    "OpenAIDotsAdapter",
    "OpenAIDotsConfig",
    "OpenAiDotsAdapter",
    "SDK_VERSION",
    "SlackBridgeTransport",
    "SlackDotsTransport",
    "TransportCallbackAction",
    "TransportCallbackResult",
    "TransportMessageResult",
    "TransportSendRequest",
    "TransportThreadMessage",
    "__version__",
    "create_adapter",
    "create_dots_transport",
    "extract_slack_attachments_text",
    "extract_slack_blocks_text",
    "extract_slack_message_text",
    "list_dots_transports",
    "map_slack_api_error",
    "normalize_slack_endpoint",
    "register_dots_transport",
    "unregister_dots_transport",
]
