"""BotBod BBP-Lite/1.0 轻量级 WSS 网关包公开导出。"""

from __future__ import annotations

from botbod_hub.gateways.bbp_lite.auth import (
    BbpAuthContext,
    authenticate_bbp_websocket,
    resolve_runtime,
)
from botbod_hub.gateways.bbp_lite.gateway import (
    BbpLiteGatewayConfig,
    BbpLiteSession,
    BbpLiteSessionManager,
    create_bbp_lite_router,
)
from botbod_hub.gateways.bbp_lite.models import (
    BBP_LITE_VERSION,
    BBP_PRIMITIVE_TYPES,
    BbpProtocolError,
    build_bbp_envelope,
    build_bbp_error_frame,
    validate_bbp_envelope,
    validate_utf8_byte_limits,
)
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator

__all__ = [
    "BBP_LITE_VERSION",
    "BBP_PRIMITIVE_TYPES",
    "BbpAuthContext",
    "BbpLiteGatewayConfig",
    "BbpLiteSession",
    "BbpLiteSessionManager",
    "BbpLiteTranslator",
    "BbpProtocolError",
    "authenticate_bbp_websocket",
    "build_bbp_envelope",
    "build_bbp_error_frame",
    "create_bbp_lite_router",
    "resolve_runtime",
    "validate_bbp_envelope",
    "validate_utf8_byte_limits",
]
