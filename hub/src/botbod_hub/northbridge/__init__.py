"""BotBod 下一代北桥架构：5 大通用协议内核 + 声明式 YAML 配方引擎 + 自动发现与智能嗅探。"""

from botbod_hub.northbridge.discovery import (
    DiscoveredBotCandidate,
    discover_local_bots,
    sniff_bot_url,
)
from botbod_hub.northbridge.drivers import (
    SUPPORTED_IM_PROVIDERS,
    A2ADriver,
    AcpLocalDriver,
    AgentCardInfo,
    HttpDeclarativeDriver,
    ImGatewayDriver,
    McpBidirectionalDriver,
    NorthbridgeDriverBase,
    fetch_agent_card,
)
from botbod_hub.northbridge.factory import (
    build_recipe_manifest,
    instantiate_northbridge_adapter,
)
from botbod_hub.northbridge.mcp_inbox import HardwareVoiceInbox, VoiceInboxMessage
from botbod_hub.northbridge.recipes import (
    CATEGORY_LABELS,
    DRIVER_METADATA,
    BotRecipe,
    DriverId,
    RecipeCategory,
    RecipeRegistry,
    eval_stream_condition,
    extract_jsonpath,
    get_default_recipe_registry,
    get_driver_metadata,
    list_category_labels,
    list_driver_metadata,
    render_template_string,
    render_template_value,
)

__all__ = [
    "A2ADriver",
    "AcpLocalDriver",
    "AgentCardInfo",
    "BotRecipe",
    "CATEGORY_LABELS",
    "DRIVER_METADATA",
    "DiscoveredBotCandidate",
    "DriverId",
    "HardwareVoiceInbox",
    "HttpDeclarativeDriver",
    "ImGatewayDriver",
    "McpBidirectionalDriver",
    "NorthbridgeDriverBase",
    "RecipeCategory",
    "RecipeRegistry",
    "SUPPORTED_IM_PROVIDERS",
    "VoiceInboxMessage",
    "build_recipe_manifest",
    "discover_local_bots",
    "eval_stream_condition",
    "extract_jsonpath",
    "fetch_agent_card",
    "get_default_recipe_registry",
    "get_driver_metadata",
    "instantiate_northbridge_adapter",
    "list_category_labels",
    "list_driver_metadata",
    "render_template_string",
    "render_template_value",
    "sniff_bot_url",
]
