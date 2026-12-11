"""BotBod 远端物理 MCP 服务统一导出入口（F16 + MCP 2.0 Events）。"""

from botbod_hub.mcp_server.app import (
    McpMountHandle,
    create_mcp_app,
    create_mcp_asgi_app,
    mount_mcp_to_fastapi,
)
from botbod_hub.mcp_server.auth import JwtTokenVerifier, extract_bot_id
from botbod_hub.mcp_server.events import (
    DEFAULT_MCP_EVENT_CATALOG,
    MAX_EVENT_PAYLOAD_BYTES,
    MCP_EVENTS_EXTENSION_ID,
    MCP_EVENTS_PROTOCOL_VERSION,
    MCP_EVENTS_REQUIRED_SCOPE,
    McpEventDefinition,
    McpEventManager,
    McpEventsConfig,
    McpEventsExtension,
    McpEventSubscription,
    build_standard_webhook_headers,
    get_or_create_mcp_event_manager,
    parse_webhook_secret,
    sign_standard_webhook,
    validate_webhook_url,
    verify_standard_webhook_signature,
)
from botbod_hub.mcp_server.middleware import McpSecurityMiddleware
from botbod_hub.mcp_server.schemas import (
    TOOL_REQUIRED_SCOPE,
    McpContractRegistry,
    McpToolContract,
    build_mcp_error_payload,
    load_mcp_contracts,
    validate_tool_input_or_error,
    validate_tool_output,
)
from botbod_hub.mcp_server.server import build_auth_settings, create_mcp_server
from botbod_hub.mcp_server.tools import StrictSchemaTool, register_physical_tools
from botbod_hub.mcp_server.wardrobe import (
    WARDROBE_MCP_TOOL_SPEC,
    WARDROBE_TOOL_NAME,
    McpWardrobeMountHandle,
    mount_mcp_wardrobe_to_fastapi,
    register_wardrobe_mcp_tool,
)

__all__ = [
    "DEFAULT_MCP_EVENT_CATALOG",
    "JwtTokenVerifier",
    "MAX_EVENT_PAYLOAD_BYTES",
    "MCP_EVENTS_EXTENSION_ID",
    "MCP_EVENTS_PROTOCOL_VERSION",
    "MCP_EVENTS_REQUIRED_SCOPE",
    "McpContractRegistry",
    "McpEventDefinition",
    "McpEventManager",
    "McpEventSubscription",
    "McpEventsConfig",
    "McpEventsExtension",
    "McpMountHandle",
    "McpSecurityMiddleware",
    "McpToolContract",
    "McpWardrobeMountHandle",
    "StrictSchemaTool",
    "TOOL_REQUIRED_SCOPE",
    "WARDROBE_MCP_TOOL_SPEC",
    "WARDROBE_TOOL_NAME",
    "build_auth_settings",
    "build_mcp_error_payload",
    "build_standard_webhook_headers",
    "create_mcp_app",
    "create_mcp_asgi_app",
    "create_mcp_server",
    "extract_bot_id",
    "get_or_create_mcp_event_manager",
    "load_mcp_contracts",
    "mount_mcp_to_fastapi",
    "mount_mcp_wardrobe_to_fastapi",
    "parse_webhook_secret",
    "register_physical_tools",
    "register_wardrobe_mcp_tool",
    "sign_standard_webhook",
    "validate_tool_input_or_error",
    "validate_tool_output",
    "validate_webhook_url",
    "verify_standard_webhook_signature",
]
