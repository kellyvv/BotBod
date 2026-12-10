"""BotBod 远端物理 MCP HTTP 应用装配与 FastAPI 无重定向挂载接口。"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp

from botbod_hub.config import HubConfig
from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.mcp_server.events import McpEventManager
from botbod_hub.mcp_server.middleware import McpSecurityMiddleware
from botbod_hub.mcp_server.server import build_auth_settings, create_mcp_server


@dataclass(frozen=True)
class McpMountHandle:
    """供 M3 主应用 app.py 统一编排生命周期的 MCP 挂载句柄。"""

    mcp_server: MCPServer
    session_manager: StreamableHTTPSessionManager
    lifespan: Callable[..., AbstractAsyncContextManager[None]]
    asgi_app: ASGIApp
    mcp_path: str
    token_verifier: JwtTokenVerifier | None = None
    event_manager: McpEventManager | None = None


def _resolve_transport_security(
    config: HubConfig,
    explicit: TransportSecuritySettings | None,
) -> TransportSecuritySettings:
    if explicit is not None:
        return explicit
    mcp_cfg = (
        config.extra_sections.get("mcp")
        if isinstance(config.extra_sections, Mapping)
        else None
    )
    mcp_map = mcp_cfg if isinstance(mcp_cfg, Mapping) else {}
    enable_rebinding = bool(mcp_map.get("enable_dns_rebinding_protection", False))
    if not enable_rebinding:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    allowed_hosts = list(mcp_map.get("allowed_hosts") or ["127.0.0.1:*", "localhost:*", "[::1]:*"])
    allowed_origins = list(
        mcp_map.get("allowed_origins")
        or ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    )
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def _resolve_json_response(config: HubConfig, explicit: bool | None) -> bool:
    """解析传输响应格式开关：默认开启 json_response=True 兼容 2 MiB 大图，支持配置覆盖。"""
    if explicit is not None:
        return bool(explicit)
    mcp_cfg = (
        config.extra_sections.get("mcp")
        if isinstance(config.extra_sections, Mapping)
        else None
    )
    if isinstance(mcp_cfg, Mapping) and "json_response" in mcp_cfg:
        return bool(mcp_cfg["json_response"])
    return True


def _make_lifespan_adapter(
    session_manager: StreamableHTTPSessionManager,
) -> Callable[..., AbstractAsyncContextManager[None]]:
    @contextlib.asynccontextmanager
    async def _lifespan(_app: Any = None) -> AsyncIterator[None]:
        async with session_manager.run():
            yield

    return _lifespan


def _build_protected_components(
    core: HubCore,
    *,
    config: HubConfig | None = None,
    name: str = "botbod-physical-mcp",
    version: str = "1.0.0",
    mcp_path: str = "/mcp",
    json_response: bool | None = None,
    stateless_http: bool = False,
    transport_security: TransportSecuritySettings | None = None,
    token_verifier: JwtTokenVerifier | None = None,
    event_manager: McpEventManager | None = None,
) -> tuple[MCPServer, Starlette, McpSecurityMiddleware]:
    cfg = config or core.config
    verifier = token_verifier or JwtTokenVerifier.from_hub_config(cfg)
    clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    sec_settings = _resolve_transport_security(cfg, transport_security)
    resolved_json_response = _resolve_json_response(cfg, json_response)

    mcp_server = create_mcp_server(
        core,
        config=cfg,
        name=name,
        version=version,
        mcp_path=clean_path,
        token_verifier=verifier,
        event_manager=event_manager,
    )
    base_app = mcp_server.streamable_http_app(
        streamable_http_path=clean_path,
        json_response=resolved_json_response,
        stateless_http=stateless_http,
        transport_security=sec_settings,
        host=cfg.http_host,
    )

    auth_settings = build_auth_settings(cfg, mcp_path=clean_path)
    resource_metadata_url: str | None = None
    if auth_settings.resource_server_url is not None:
        resource_metadata_url = str(build_resource_metadata_url(auth_settings.resource_server_url))

    protected_asgi = McpSecurityMiddleware(
        base_app,
        core=core,
        token_verifier=verifier,
        session_manager=mcp_server.session_manager,
        mcp_path=clean_path,
        resource_metadata_url=resource_metadata_url,
    )
    return mcp_server, base_app, protected_asgi


def create_mcp_asgi_app(
    core: HubCore,
    *,
    config: HubConfig | None = None,
    name: str = "botbod-physical-mcp",
    version: str = "1.0.0",
    mcp_path: str = "/mcp",
    json_response: bool | None = None,
    stateless_http: bool = False,
    transport_security: TransportSecuritySettings | None = None,
    token_verifier: JwtTokenVerifier | None = None,
    event_manager: McpEventManager | None = None,
) -> McpSecurityMiddleware:
    """构建外层带 OAuth 2.1 防护拦截链的纯 ASGI 应用，并附加 mcp_server 等生命周期属性。"""
    mcp_server, _base_app, protected_asgi = _build_protected_components(
        core,
        config=config,
        name=name,
        version=version,
        mcp_path=mcp_path,
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=transport_security,
        token_verifier=token_verifier,
        event_manager=event_manager,
    )
    protected_asgi.mcp_server = mcp_server  # type: ignore[attr-defined]
    protected_asgi.mcp_events = getattr(mcp_server, "mcp_events", None)  # type: ignore[attr-defined]
    protected_asgi.lifespan = _make_lifespan_adapter(mcp_server.session_manager)  # type: ignore[attr-defined]
    return protected_asgi


def create_mcp_app(
    core: HubCore,
    *,
    config: HubConfig | None = None,
    name: str = "botbod-physical-mcp",
    version: str = "1.0.0",
    mcp_path: str = "/mcp",
    json_response: bool | None = None,
    stateless_http: bool = False,
    transport_security: TransportSecuritySettings | None = None,
    token_verifier: JwtTokenVerifier | None = None,
    event_manager: McpEventManager | None = None,
) -> Starlette:
    """构建带独立 lifespan 与 .state.session_manager 的 Starlette 应用供 mcp_port 独立运行。"""
    cfg = config or core.config
    clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    mcp_server, base_app, protected_asgi = _build_protected_components(
        core,
        config=cfg,
        name=name,
        version=version,
        mcp_path=clean_path,
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=transport_security,
        token_verifier=token_verifier,
        event_manager=event_manager,
    )

    routes: list[BaseRoute] = [
        Route(
            clean_path,
            endpoint=protected_asgi,
            methods=["GET", "POST", "DELETE"],
            name="mcp_physical_endpoint",
        )
    ]
    if not cfg.disable_public_endpoints:
        for route in base_app.routes:
            if isinstance(route, Route) and route.path != clean_path:
                routes.append(route)

    lifespan = _make_lifespan_adapter(mcp_server.session_manager)
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.mcp_server = mcp_server
    app.state.session_manager = mcp_server.session_manager
    app.state.mcp_events = getattr(mcp_server, "mcp_events", None)
    app.mcp_server = mcp_server  # type: ignore[attr-defined]
    app.session_manager = mcp_server.session_manager  # type: ignore[attr-defined]
    app.mcp_events = getattr(mcp_server, "mcp_events", None)  # type: ignore[attr-defined]
    return app


def mount_mcp_to_fastapi(
    fastapi_app: FastAPI,
    core: HubCore,
    *,
    config: HubConfig | None = None,
    name: str = "botbod-physical-mcp",
    version: str = "1.0.0",
    mcp_path: str = "/mcp",
    json_response: bool | None = None,
    stateless_http: bool = False,
    transport_security: TransportSecuritySettings | None = None,
    token_verifier: JwtTokenVerifier | None = None,
    event_manager: McpEventManager | None = None,
) -> McpMountHandle:
    """无 307 重定向地将远端物理 MCP 服务直连挂载到 FastAPI 应用，并返回生命周期句柄。"""
    cfg = config or core.config
    clean_path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    mcp_server, base_app, protected_asgi = _build_protected_components(
        core,
        config=cfg,
        name=name,
        version=version,
        mcp_path=clean_path,
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=transport_security,
        token_verifier=token_verifier,
        event_manager=event_manager,
    )

    # 通过直连 Route 精确匹配 clean_path，绝不使用 fastapi_app.mount 避免 307 重定向
    mcp_route = Route(
        clean_path,
        endpoint=protected_asgi,
        methods=["GET", "POST", "DELETE"],
        name="mcp_physical_endpoint",
        include_in_schema=False,
    )
    fastapi_app.router.routes.insert(0, mcp_route)

    if not cfg.disable_public_endpoints:
        existing_paths = {getattr(r, "path", None) for r in fastapi_app.router.routes}
        for route in base_app.routes:
            if (
                isinstance(route, Route)
                and route.path != clean_path
                and route.path not in existing_paths
            ):
                fastapi_app.router.routes.append(route)

    resolved_events = getattr(mcp_server, "mcp_events", None)
    handle = McpMountHandle(
        mcp_server=mcp_server,
        session_manager=mcp_server.session_manager,
        lifespan=_make_lifespan_adapter(mcp_server.session_manager),
        asgi_app=protected_asgi,
        mcp_path=clean_path,
        token_verifier=protected_asgi.token_verifier,
        event_manager=resolved_events,
    )
    fastapi_app.state.mcp_handle = handle
    fastapi_app.state.mcp_server = mcp_server
    fastapi_app.state.mcp_session_manager = mcp_server.session_manager
    fastapi_app.state.mcp_events = resolved_events
    return handle


__all__ = [
    "McpMountHandle",
    "create_mcp_app",
    "create_mcp_asgi_app",
    "mount_mcp_to_fastapi",
]
