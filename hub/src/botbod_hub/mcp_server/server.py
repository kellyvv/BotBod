"""BotBod 远端物理 MCP 服务工厂模块（基于 mcp==2.3.0 MCPServer）。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer

from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.mcp_server.events import (
    McpEventManager,
    McpEventsExtension,
    get_or_create_mcp_event_manager,
)
from botbod_hub.mcp_server.tools import register_physical_tools

_DEFAULT_ISSUER_URL = "https://auth.botbod.invalid"


def _is_http_url(val: Any) -> bool:
    return isinstance(val, str) and (val.startswith("http://") or val.startswith("https://"))


def build_auth_settings(config: HubConfig, *, mcp_path: str = "/mcp") -> AuthSettings:
    """依据 HubConfig 构造消除弃用告警的 AuthSettings。"""
    mcp_cfg = (
        config.extra_sections.get("mcp")
        if isinstance(config.extra_sections, Mapping)
        else None
    )
    mcp_map = mcp_cfg if isinstance(mcp_cfg, Mapping) else {}

    raw_issuer = mcp_map.get("issuer_url") or mcp_map.get("issuer")
    issuer_url = str(raw_issuer).strip() if _is_http_url(raw_issuer) else _DEFAULT_ISSUER_URL

    raw_resource = mcp_map.get("resource_server_url")
    if _is_http_url(raw_resource):
        resource_server_url = str(raw_resource).strip()
    else:
        scheme = "https" if config.tls_enabled else "http"
        clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
        resource_server_url = f"{scheme}://{config.http_host}:{config.mcp_port}{clean_path}"

    # 显式设置 validate_token_resource=False 消除 MCPDeprecationWarning，
    # 令牌签名、有效期与可选 aud/iss 统一由 JwtTokenVerifier 校验。
    return AuthSettings(
        issuer_url=issuer_url,  # type: ignore[arg-type]
        resource_server_url=resource_server_url,  # type: ignore[arg-type]
        validate_token_resource=False,
        required_scopes=None,
    )


def create_mcp_server(
    core: HubCore,
    *,
    config: HubConfig | None = None,
    name: str = "botbod-physical-mcp",
    version: str = "1.0.0",
    mcp_path: str = "/mcp",
    token_verifier: JwtTokenVerifier | None = None,
    event_manager: McpEventManager | None = None,
) -> MCPServer:
    """构建已注册 6 大物理工具、MCP 2.0 事件扩展与 OAuth 2.1 验签器的 MCPServer 实例。"""
    cfg = config or core.config
    verifier = token_verifier or JwtTokenVerifier.from_hub_config(cfg)
    auth_settings = build_auth_settings(cfg, mcp_path=mcp_path)
    resolved_events = event_manager or get_or_create_mcp_event_manager(core)
    events_ext = McpEventsExtension(resolved_events)

    mcp_server = MCPServer(
        name=name,
        title="BotBod 远端物理终端 MCP 服务",
        description="提供严格受安全策略、物理审批门控与防篡改审计账本约束的实体硬件工具接口。",
        version=version,
        auth=auth_settings,
        token_verifier=verifier,
        extensions=[events_ext],
        lifespan=None,
    )
    register_physical_tools(mcp_server, core)
    mcp_server.mcp_events = resolved_events  # type: ignore[attr-defined]
    return mcp_server


__all__ = ["build_auth_settings", "create_mcp_server"]
