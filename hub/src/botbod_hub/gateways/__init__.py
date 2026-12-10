"""BotBod 中枢南向纯自主 BBP-Lite/1.0 网关与设备配网路由统一装配入口。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, FastAPI

from botbod_hub.gateways.bbp_lite import (
    BbpLiteGatewayConfig,
    BbpLiteSession,
    BbpLiteSessionManager,
    BbpLiteTranslator,
    create_bbp_lite_router,
)
from botbod_hub.provisioning import (
    ProvisioningTokenService,
    create_provisioning_router,
    get_or_create_token_service,
)


@dataclass(frozen=True, slots=True)
class GatewayMountResult:
    """南向自主网关与设备配网服务一次性总装配结果句柄。"""

    token_service: ProvisioningTokenService
    provisioning_router: APIRouter
    bbp_lite_router: APIRouter


def _sync_runtime_handles(
    runtime: Any,
    *,
    token_service: ProvisioningTokenService,
) -> None:
    """尽最大努力将共享令牌服务回填到运行容器（冻结对象自动跳过）。"""
    if runtime is None:
        return
    try:
        current = getattr(runtime, "token_service", None)
        if current is None or current is not token_service:
            runtime.token_service = token_service
    except (AttributeError, TypeError):
        pass


def register_all_gateways(
    app: FastAPI,
    runtime: Any,
    *,
    token_service: ProvisioningTokenService | None = None,
) -> GatewayMountResult:
    """将纯自主设备配网路由与 BBP-Lite/1.0 南向网关挂载到 FastAPI 应用。"""
    shared_tokens = get_or_create_token_service(runtime, token_service=token_service)
    _sync_runtime_handles(runtime, token_service=shared_tokens)

    prov_router = create_provisioning_router(runtime, token_service=shared_tokens)
    bbp_router = create_bbp_lite_router(runtime)

    app.include_router(prov_router)
    app.include_router(bbp_router)

    return GatewayMountResult(
        token_service=shared_tokens,
        provisioning_router=prov_router,
        bbp_lite_router=bbp_router,
    )


__all__ = [
    "BbpLiteGatewayConfig",
    "BbpLiteSession",
    "BbpLiteSessionManager",
    "BbpLiteTranslator",
    "GatewayMountResult",
    "ProvisioningTokenService",
    "create_bbp_lite_router",
    "create_provisioning_router",
    "get_or_create_token_service",
    "register_all_gateways",
]
