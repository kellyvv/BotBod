"""BotBod 统一可视化控制台后端路由与受控静态前端承载模块。"""

from __future__ import annotations

import json
import mimetypes
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from botbod_hub import __version__
from botbod_hub.console.auth import (
    ConsoleAuthError,
    ConsoleAuthManager,
    extract_client_ip,
    hash_admin_password,
    is_local_or_private_ip,
    request_has_forwarded_public_origin,
    verify_admin_password,
)
from botbod_hub.console.bootstrap import ConsoleStateStore
from botbod_hub.console.evolution_routes import build_evolution_router
from botbod_hub.console.hot_reload import ConsoleOrchestrator
from botbod_hub.console.stream import ConsoleEventStream
from botbod_hub.console.tunnel_manager import PublicTunnelManager
from botbod_hub.core.errors import CoreError
from botbod_hub.core.wardrobe import describe_wardrobe, validate_outfit_id
from botbod_hub.i18n import resolve_request_lang, t
from botbod_hub.network.mdns import MdnsBroadcaster
from botbod_hub.security.errors import SecurityPolicyError
from botbod_hub.security.net_guard import NetGuardError
from botbod_hub.security.redaction import mask_secrets, redact_value

_ALLOWED_STATIC_EXTENSIONS = frozenset(
    {
        ".html",
        ".js",
        ".css",
        ".json",
        ".svg",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".ico",
        ".woff2",
        ".bbdv",
    }
)
_EXPLICIT_STATIC_MEDIA_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".bin": "application/octet-stream",
    ".bbdv": "application/octet-stream",
}
_ALLOWED_FIRMWARE_EXTENSIONS = frozenset(
    {".json", ".bin", ".bbdv", ".jpg", ".jpeg", ".webp", ".png"}
)


class BootstrapInitRequest(BaseModel):
    hub_name: str | None = Field(default=None, min_length=1, max_length=64)
    admin_password: str = Field(min_length=6, max_length=128)
    network_mode: str = Field(default="lan", pattern="^(lan|quick_tunnel|named_tunnel)$")
    public_base_url: str = Field(default="", max_length=255)


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


class TunnelUpdateRequest(BaseModel):
    mode: str = Field(pattern="^(lan|quick_tunnel|named_tunnel)$")
    public_base_url: str | None = Field(default=None, max_length=255)
    tunnel_token: str | None = Field(default=None, max_length=2048)
    remote_console_enabled: bool | None = None


class TunnelStartRequest(BaseModel):
    mode: str = Field(default="quick_tunnel", pattern="^(quick_tunnel|named_tunnel)$")
    public_base_url: str | None = Field(default=None, max_length=255)
    tunnel_token: str | None = Field(default=None, max_length=2048)
    wait_timeout_s: float = Field(default=12.0, ge=0.2, le=30.0)


class TunnelStopRequest(BaseModel):
    reset_to_lan: bool = False


class McpOnboardingRequest(BaseModel):
    target: str = Field(
        default="grok",
        pattern="^(grok|openclaw|claude|claude_channel|chatgpt|openai_dots|generic_mcp)$",
    )
    token_mode: str = Field(default="static", pattern="^(static|jwt)$")
    bot_id: str | None = Field(default=None, max_length=64)
    rotate_static: bool = False
    ttl_s: int = Field(default=86400, ge=300, le=86400 * 30)


class MediaUpdateRequest(BaseModel):
    mode: str | None = Field(default=None, pattern="^(stub|cloud|local)$")
    stt_engine: str | None = Field(default=None, max_length=64)
    tts_engine: str | None = Field(default=None, max_length=64)
    whisper_model: str | None = Field(default=None, max_length=64)
    whisper_device: str | None = Field(default=None, max_length=32)
    whisper_compute_type: str | None = Field(default=None, max_length=32)
    stt_language: str | None = Field(default=None, max_length=32)
    stt_api_base: str | None = Field(default=None, max_length=255)
    stt_model: str | None = Field(default=None, max_length=128)
    stt_api_key: str | None = Field(default=None, max_length=512)
    tts_voice: str | None = Field(default=None, max_length=128)
    tts_api_base: str | None = Field(default=None, max_length=255)
    tts_model: str | None = Field(default=None, max_length=128)
    tts_api_key: str | None = Field(default=None, max_length=512)
    piper_model_path: str | None = Field(default=None, max_length=512)
    auto_tts_on_bot_reply: bool | None = None
    stt_url: str | None = Field(default=None, max_length=255)
    tts_url: str | None = Field(default=None, max_length=255)
    voice: str | None = Field(default=None, max_length=128)
    api_key: str | None = Field(default=None, max_length=512)
    clear_secrets: list[str] = Field(default_factory=list)


class TestTtsRequest(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=240)
    target: str = Field(default="browser", pattern="^(browser|device|both)$")
    node_id: str | None = Field(default=None, max_length=128)
    voice_id: str | None = Field(default=None, max_length=128)
    volume_pct: int = Field(default=75, ge=0, le=100)


class BotCreateRequest(BaseModel):
    bot_id: str = Field(min_length=3, max_length=64)
    template_id: str = Field(default="", max_length=64)
    recipe_id: str | None = Field(default=None, max_length=64)
    display_name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=512)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    make_default: bool = False


class BotSniffRequest(BaseModel):
    url: str = Field(min_length=4, max_length=512)
    api_key: str = Field(default="", max_length=512)


class BotRemoteAssistantsRequest(BaseModel):
    recipe_id: str = Field(default="", max_length=64)
    bot_id: str | None = Field(default=None, max_length=64)
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=512)
    workspace_id: str = Field(default="", max_length=128)


class BotGreetRequest(BaseModel):
    prompt: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
    )
    speak_on_device: bool = True
    node_id: str | None = Field(default=None, max_length=128)
    timeout_s: float = Field(default=12.0, ge=1.0, le=30.0)


class BotSaveRequest(BaseModel):
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    make_default: bool = False
    clear_secrets: list[str] = Field(default_factory=list)


class RoutingUpdateRequest(BaseModel):
    default_bot_id: str | None = Field(default=None, max_length=64)
    voice_aliases: dict[str, list[str]] | None = None


class DeviceProvisionRequest(BaseModel):
    device_name: str | None = Field(default=None, min_length=1, max_length=64)
    board_id: str | None = Field(default=None, max_length=64)
    device_id: str | None = Field(default=None, max_length=64)
    default_bot_id: str | None = Field(default=None, max_length=64)
    mode: str = Field(
        default="usb_serial",
        pattern="^(usb_serial|bbp_lite|ble_companion|wifi_softap)$",
    )


class DeviceUpdateRequest(BaseModel):
    active_bot_id: str | None = Field(default=None, max_length=64)
    allowed_bots: list[str] | None = None
    allowed_bots_restricted: bool | None = None
    dnd_enabled: bool | None = None
    camera_authorized: bool | None = None


class WardrobeUpdateRequest(BaseModel):
    outfit_id: str | None = Field(default=None, max_length=48)
    custom_prompt: str | None = Field(default=None, max_length=120)
    effect: str | None = Field(default=None, max_length=32)
    auto_enabled: bool | None = None
    clear_all: bool = False


class WardrobeCustomRequest(BaseModel):
    prompt: str = Field(min_length=2, max_length=120)
    name_zh: str | None = Field(default=None, max_length=32)
    name_en: str | None = Field(default=None, max_length=32)
    node_id: str | None = Field(default=None, max_length=128)
    auto_install: bool = True


class WardrobeAutoRulesRequest(BaseModel):
    auto_enabled: bool | None = None
    daily_enabled: bool | None = None
    day_night_enabled: bool | None = None
    weather_enabled: bool | None = None
    current_weather: str | None = Field(default=None, max_length=24)
    night_start_hour: int | None = Field(default=None, ge=0, le=23)
    night_end_hour: int | None = Field(default=None, ge=0, le=23)
    day_outfit_id: str | None = Field(default=None, max_length=48)
    night_outfit_id: str | None = Field(default=None, max_length=48)
    rain_outfit_id: str | None = Field(default=None, max_length=48)
    snow_outfit_id: str | None = Field(default=None, max_length=48)
    daily_pool: list[str] | None = None
    apply_now: bool = False


class SecurityPolicyUpdateRequest(BaseModel):
    dnd_enabled: bool | None = None
    quiet_hours: dict[str, Any] | None = None
    approval_timeout_s: float | None = Field(default=None, gt=1.0, le=600.0)
    camera_authorized_nodes: list[str] | None = None
    require_physical_for_high_risk: bool | None = None
    require_approval_for_camera: bool | None = None


def _is_secure_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def _validate_public_url(url: str, *, lang: str | None = None) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ConsoleAuthError(
            t("console.auth.invalid_public_url_scheme", lang=lang),
            status_code=400,
            code="INVALID_PUBLIC_URL",
        )
    if any(ch in cleaned for ch in (" ", "\r", "\n", "\t", "@", '"', "'")):
        raise ConsoleAuthError(
            t("console.auth.invalid_public_url_chars", lang=lang),
            status_code=400,
            code="INVALID_PUBLIC_URL",
        )
    return cleaned


class ConsoleHandle:
    """挂载至 FastAPI 应用的控制面运行句柄。"""

    def __init__(
        self,
        *,
        store: ConsoleStateStore,
        auth: ConsoleAuthManager,
        orchestrator: ConsoleOrchestrator,
        stream: ConsoleEventStream,
        tunnel: PublicTunnelManager | None = None,
    ) -> None:
        self.store = store
        self.auth = auth
        self.orchestrator = orchestrator
        self.stream = stream
        self.tunnel = tunnel or orchestrator.tunnel_manager


def mount_console_to_fastapi(
    app: FastAPI,
    *,
    runtime: Any,
    plugin_dirs: Sequence[Path],
    web_dir: Path | None = None,
    auto_bootstrapped: bool = False,
    tunnel_manager: PublicTunnelManager | None = None,
    mdns_broadcaster: MdnsBroadcaster | None = None,
) -> ConsoleHandle:
    """在 FastAPI 中枢应用上挂载 /api/console/* 控制面接口与受控静态网页控制台。"""
    store = ConsoleStateStore(runtime.config, auto_bootstrapped=auto_bootstrapped)
    auth = ConsoleAuthManager()
    orchestrator = ConsoleOrchestrator(
        runtime=runtime,
        plugin_dirs=plugin_dirs,
        store=store,
        tunnel_manager=tunnel_manager,
        mdns_broadcaster=mdns_broadcaster,
    )
    stream = ConsoleEventStream(runtime.core.event_bus)

    # 启动时将已持久化的语音别名与默认安全状态同步进内存路由与安全策略
    saved_state = store.get_state_copy()
    if saved_state["routing"].get("voice_aliases"):
        runtime.core.router.set_voice_aliases(saved_state["routing"]["voice_aliases"])

    @app.exception_handler(ConsoleAuthError)
    async def _console_auth_exc_handler(_req: Request, exc: ConsoleAuthError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "message": exc.message},
        )

    router = APIRouter(prefix="/api/console", tags=["console"])

    def _remote_enabled() -> bool:
        return bool(store.get_state_copy()["network"].get("remote_console_enabled", False))

    def _audit_console_action(
        *,
        command: str,
        params: Mapping[str, Any],
        reason: str,
        final: str = "allow",
    ) -> None:
        """将控制面关键管理变更同步写入防篡改审计哈希链账本。"""
        try:
            runtime.core.ledger.append(
                command=command,
                params=redact_value(dict(params)),
                layer1="allow",
                layer2="allow",
                final=final,
                reason=reason,
            )
        except Exception:  # noqa: BLE001
            pass

    @router.get("/bootstrap/status")
    async def get_bootstrap_status(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.enforce_access_boundary(
            request, remote_console_enabled=_remote_enabled(), lang=lang
        )
        state = store.get_state_copy()
        sess = auth.get_session(request)
        return JSONResponse(
            status_code=200,
            content={
                "initialized": store.is_initialized(),
                "auto_bootstrapped": store.auto_bootstrapped,
                "version": __version__,
                "hub_name": (
                    state.get("hub_name") or t("console.common.default_hub_name", lang=lang)
                ),
                "remote_console_enabled": bool(
                    state["network"].get("remote_console_enabled", False)
                ),
                "authenticated": sess is not None,
                "csrf_token": sess.csrf_token if sess is not None else None,
            },
        )

    @router.post("/bootstrap/init")
    async def post_bootstrap_init(
        request: Request,
        body: BootstrapInitRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.enforce_access_boundary(
            request,
            remote_console_enabled=False,
            require_loopback=True,
            lang=lang,
        )
        if store.is_initialized():
            raise ConsoleAuthError(
                t("console.auth.already_initialized", lang=lang),
                status_code=409,
                code="ALREADY_INITIALIZED",
            )
        clean_public = _validate_public_url(body.public_base_url, lang=lang)
        pwd_hash = hash_admin_password(body.admin_password, lang=lang)
        resolved_hub_name = (
            body.hub_name.strip()
            if isinstance(body.hub_name, str) and body.hub_name.strip()
            else t("console.common.default_hub_name", lang=lang)
        )
        state = store.mark_initialized(
            hub_name=resolved_hub_name,
            admin_password_hash=pwd_hash,
            network_mode=body.network_mode,
            public_base_url=clean_public,
        )
        session = auth.create_session(extract_client_ip(request))
        _audit_console_action(
            command="console.bootstrap.init",
            params={"hub_name": state["hub_name"], "network_mode": body.network_mode},
            reason=t("console.audit.bootstrap_init", lang=lang),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.bootstrap.event_title", lang=lang),
            summary=t("console.bootstrap.event_summary", lang=lang, hub_name=state["hub_name"]),
        )
        resp = JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "initialized": True,
                "hub_name": state["hub_name"],
                "csrf_token": session.csrf_token,
            },
        )
        auth.set_session_cookie(resp, session, secure=_is_secure_request(request))
        return resp

    @router.post("/auth/login")
    async def post_login(request: Request, body: LoginRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.enforce_access_boundary(
            request, remote_console_enabled=_remote_enabled(), lang=lang
        )
        if not store.is_initialized():
            raise ConsoleAuthError(
                t("console.auth.not_initialized", lang=lang),
                status_code=409,
                code="NOT_INITIALIZED",
            )
        client_ip = extract_client_ip(request)
        auth.check_rate_limit(client_ip, lang=lang)
        if not verify_admin_password(body.password, store.get_admin_password_hash()):
            auth.record_login_failure(client_ip)
            raise ConsoleAuthError(
                t("console.auth.invalid_password", lang=lang),
                status_code=401,
                code="INVALID_PASSWORD",
            )
        auth.reset_login_failures(client_ip)
        session = auth.create_session(client_ip)
        resp = JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "authenticated": True,
                "csrf_token": session.csrf_token,
            },
        )
        auth.set_session_cookie(resp, session, secure=_is_secure_request(request))
        return resp

    @router.post("/auth/logout")
    async def post_logout(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        auth.revoke_session(request)
        resp = JSONResponse(status_code=200, content={"ok": True})
        auth.clear_session_cookie(resp)
        return resp

    @router.get("/overview")
    async def get_overview(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        state = store.get_state_copy()
        tunnel_st = orchestrator.get_tunnel_status(lang=lang)
        endpoints = tunnel_st["endpoints"]
        bots_payload = orchestrator.list_bot_cards(lang=lang)
        devices = orchestrator.list_devices_view()
        sec_policy = orchestrator.get_security_policy()
        media_view = orchestrator.get_media_config_view()
        enabled_bots = sum(1 for b in bots_payload["bots"] if b["enabled"])
        online_devices = sum(1 for d in devices if d["online"])
        return JSONResponse(
            status_code=200,
            content={
                "hub_name": (
                    state.get("hub_name") or t("console.common.default_hub_name", lang=lang)
                ),
                "version": __version__,
                "initialized": store.is_initialized(),
                "health": "ok",
                "mcp_url": endpoints["mcp_url"],
                "network": {
                    "mode": tunnel_st["mode"],
                    "public_base_url": tunnel_st["public_base_url"],
                    "local_base_url": endpoints["local_base_url"],
                    "lan_url": endpoints["lan_url"],
                    "mdns_url": endpoints["mdns_url"],
                    "tunnel_status": tunnel_st["state"],
                    "tunnel_running": tunnel_st["running"],
                    "cloudflared_available": tunnel_st["cloudflared_available"],
                    "tunnel_token_configured": store.has_tunnel_token(),
                    "remote_console_enabled": bool(
                        state["network"].get("remote_console_enabled", False)
                    ),
                    "mdns": tunnel_st["mdns"],
                },
                "counts": {
                    "bots_enabled": enabled_bots,
                    "bots_total": len(bots_payload["bots"]),
                    "devices_online": online_devices,
                    "devices_total": len(devices),
                    "pending_approvals": len(sec_policy["pending_approvals"]),
                },
                "dnd_enabled": bool(sec_policy["dnd_enabled"]),
                "default_bot_id": bots_payload["default_bot_id"],
                "media": media_view,
            },
        )

    @router.get("/network/tunnel/status")
    async def get_network_tunnel_status(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(status_code=200, content=orchestrator.get_tunnel_status(lang=lang))

    @router.post("/network/tunnel/start")
    async def post_network_tunnel_start(
        request: Request,
        body: TunnelStartRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        clean_public = (
            _validate_public_url(body.public_base_url, lang=lang)
            if body.public_base_url is not None
            else None
        )
        try:
            st = await orchestrator.start_public_tunnel(
                mode=body.mode,
                public_base_url=clean_public,
                tunnel_token=body.tunnel_token,
                wait_timeout_s=body.wait_timeout_s,
                lang=lang,
            )
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="INVALID_TUNNEL_CONFIG") from exc
        _audit_console_action(
            command="console.network.tunnel_start",
            params={
                "mode": body.mode,
                "state": st["state"],
                "public_base_url": st["public_base_url"],
            },
            reason=t(
                "console.audit.tunnel_start",
                lang=lang,
                mode=body.mode,
                state=st["state"],
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.tunnel.start_title", lang=lang),
            summary=st["public_base_url"]
            or st["last_error"]
            or t(
                "console.tunnel.start_summary_fallback",
                lang=lang,
                mode=body.mode,
                state=st["state"],
            ),
        )
        return JSONResponse(status_code=200, content={"ok": st["state"] != "error", **st})

    @router.post("/network/tunnel/stop")
    async def post_network_tunnel_stop(
        request: Request,
        body: TunnelStopRequest | None = None,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        reset_lan = bool(body.reset_to_lan) if body is not None else False
        st = await orchestrator.stop_public_tunnel(reset_to_lan=reset_lan, lang=lang)
        _audit_console_action(
            command="console.network.tunnel_stop",
            params={"reset_to_lan": reset_lan},
            reason=t("console.audit.tunnel_stop", lang=lang),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.tunnel.stop_title", lang=lang),
            summary=(
                t("console.tunnel.stop_summary_lan", lang=lang)
                if reset_lan
                else t("console.tunnel.stop_summary_process", lang=lang)
            ),
        )
        return JSONResponse(status_code=200, content={"ok": True, **st})

    @router.post("/mcp/onboarding")
    async def post_mcp_onboarding(
        request: Request,
        body: McpOnboardingRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            bundle = orchestrator.build_mcp_onboarding(
                target=body.target,
                token_mode=body.token_mode,
                bot_id=body.bot_id,
                rotate_static=body.rotate_static,
                ttl_s=body.ttl_s,
                lang=lang,
            )
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="INVALID_ONBOARDING") from exc
        except RuntimeError as exc:
            raise ConsoleAuthError(
                str(exc), status_code=409, code="MCP_SIGNING_UNAVAILABLE"
            ) from exc
        _audit_console_action(
            command="console.mcp.onboarding",
            params={
                "target": body.target,
                "token_mode": body.token_mode,
                "rotate_static": body.rotate_static,
            },
            reason=t(
                "console.audit.mcp_onboarding",
                lang=lang,
                target=body.target,
                token_mode=body.token_mode,
            ),
        )
        return JSONResponse(status_code=200, content=bundle)

    @router.put("/network/tunnel")
    async def put_network_tunnel(request: Request, body: TunnelUpdateRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        clean_public = (
            _validate_public_url(body.public_base_url, lang=lang)
            if body.public_base_url is not None
            else None
        )
        effective_public = (
            clean_public
            if clean_public is not None
            else str(store.get_state_copy().get("network", {}).get("public_base_url") or "")
        )
        if body.mode == "named_tunnel" and not effective_public.startswith("https://"):
            raise ConsoleAuthError(
                t("console.tunnel.missing_https_url", lang=lang),
                status_code=400,
                code="MISSING_PUBLIC_BASE_URL",
            )
        if body.mode == "lan":
            await orchestrator.stop_public_tunnel(reset_to_lan=False, lang=lang)
        else:
            orchestrator.tunnel.clear_error_state()
        updated_net = store.update_network(
            mode=body.mode,
            public_base_url=clean_public,
            tunnel_token=body.tunnel_token,
            remote_console_enabled=body.remote_console_enabled,
        )
        _audit_console_action(
            command="console.network.update",
            params={
                "mode": updated_net["mode"],
                "public_base_url": updated_net["public_base_url"],
            },
            reason=t("console.audit.network_update", lang=lang),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.tunnel.update_title", lang=lang),
            summary=t("console.tunnel.update_summary", lang=lang, mode=updated_net["mode"]),
        )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "network": updated_net,
                "endpoints": orchestrator.build_network_endpoints(),
                "tunnel": orchestrator.get_tunnel_status(lang=lang),
            },
        )

    @router.get("/media")
    async def get_media(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(status_code=200, content=orchestrator.get_media_config_view())

    @router.put("/media")
    async def put_media(request: Request, body: MediaUpdateRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            updated = await orchestrator.apply_media_config(
                mode=body.mode,
                stt_engine=body.stt_engine,
                tts_engine=body.tts_engine,
                whisper_model=body.whisper_model,
                whisper_device=body.whisper_device,
                whisper_compute_type=body.whisper_compute_type,
                stt_language=body.stt_language,
                stt_api_base=body.stt_api_base,
                stt_model=body.stt_model,
                stt_api_key=body.stt_api_key,
                tts_voice=body.tts_voice,
                tts_api_base=body.tts_api_base,
                tts_model=body.tts_model,
                tts_api_key=body.tts_api_key,
                piper_model_path=body.piper_model_path,
                auto_tts_on_bot_reply=body.auto_tts_on_bot_reply,
                stt_url=body.stt_url,
                tts_url=body.tts_url,
                voice=body.voice,
                api_key=body.api_key,
                clear_secrets=body.clear_secrets,
            )
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="INVALID_MEDIA_CONFIG") from exc
        _audit_console_action(
            command="console.media.update",
            params={
                "stt_engine": updated["stt_engine"],
                "tts_engine": updated["tts_engine"],
                "auto_tts_on_bot_reply": updated["auto_tts_on_bot_reply"],
            },
            reason=t(
                "console.audit.media_update",
                lang=lang,
                stt=updated["stt_engine"],
                tts=updated["tts_engine"],
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.media.update_title", lang=lang),
            summary=f"STT: {updated['stt_engine']} · TTS: {updated['tts_engine']}",
        )
        return JSONResponse(status_code=200, content={"ok": True, "media": updated})

    @router.post("/media/test-tts")
    async def post_media_test_tts(request: Request, body: TestTtsRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        effective_text = (
            body.text
            if isinstance(body.text, str) and body.text.strip()
            else t("console.common.default_tts_text", lang=lang)
        )
        try:
            resp_payload = await orchestrator.test_tts_output(
                text=effective_text,
                target=body.target,
                node_id=body.node_id,
                voice_id=body.voice_id,
                volume_pct=body.volume_pct,
                lang=lang,
            )
            return JSONResponse(status_code=200, content=resp_payload)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "target": body.target,
                    "byte_length": 0,
                    "mode": "stub" if runtime.core.media.config.stub_enabled else "live",
                    "detail": t(
                        "console.media.not_ready",
                        lang=lang,
                        error=mask_secrets(str(exc)),
                    ),
                },
            )

    @router.get("/northbridge/recipes")
    async def get_northbridge_recipes(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content=orchestrator.get_northbridge_recipes_catalog(lang=lang),
        )

    @router.get("/northbridge/discover")
    async def get_northbridge_discover(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        res = await orchestrator.discover_local_bots(lang=lang)
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/northbridge/sniff")
    async def post_northbridge_sniff(request: Request, body: BotSniffRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.sniff_bot_url(body.url, api_key=body.api_key, lang=lang)
        except Exception as exc:  # noqa: BLE001
            raise ConsoleAuthError(
                mask_secrets(str(exc)), status_code=400, code="SNIFF_INVALID_URL"
            ) from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/northbridge/remote-assistants")
    async def post_northbridge_remote_assistants(
        request: Request,
        body: BotRemoteAssistantsRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.list_remote_assistants(
                recipe_id=body.recipe_id,
                bot_id=body.bot_id,
                base_url=body.base_url,
                api_key=body.api_key,
                workspace_id=body.workspace_id,
                lang=lang,
            )
        except NetGuardError as exc:
            raise ConsoleAuthError(
                mask_secrets(exc.message), status_code=400, code=exc.code
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConsoleAuthError(
                mask_secrets(str(exc)), status_code=400, code="REMOTE_ASSISTANTS_FAILED"
            ) from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.get("/bots")
    async def get_bots(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(status_code=200, content=orchestrator.list_bot_cards(lang=lang))

    @router.post("/bots")
    async def post_create_bot(request: Request, body: BotCreateRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.create_custom_bot(
                bot_id=body.bot_id,
                template_id=body.template_id,
                recipe_id=body.recipe_id,
                display_name=body.display_name,
                description=body.description,
                enabled=body.enabled,
                raw_config=body.config,
                make_default=body.make_default,
                lang=lang,
            )
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="BOT_CREATE_INVALID") from exc
        source_label = body.recipe_id or body.template_id
        _audit_console_action(
            command="console.bot.create",
            params={
                "bot_id": body.bot_id,
                "template_id": body.template_id,
                "recipe_id": body.recipe_id,
                "enabled": body.enabled,
            },
            reason=t(
                "console.audit.bot_create",
                lang=lang,
                bot_id=body.bot_id,
                source=source_label,
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=body.bot_id,
            title=t("console.bot.create_title", lang=lang),
            summary=t(
                "console.bot.create_summary",
                lang=lang,
                display_name=body.display_name,
                bot_id=body.bot_id,
            ),
        )
        return JSONResponse(status_code=201, content=redact_value(res))

    @router.delete("/bots/{bot_id}")
    async def delete_bot(request: Request, bot_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.delete_custom_bot(bot_id, lang=lang)
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="BOT_DELETE_DENIED") from exc
        _audit_console_action(
            command="console.bot.delete",
            params={"bot_id": bot_id},
            reason=t("console.audit.bot_delete", lang=lang, bot_id=bot_id),
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=bot_id,
            title=t("console.bot.delete_title", lang=lang),
            summary=t("console.bot.delete_summary", lang=lang, bot_id=bot_id),
        )
        return JSONResponse(status_code=200, content=res)

    @router.put("/bots/{bot_id}")
    async def put_bot(request: Request, bot_id: str, body: BotSaveRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.save_and_reload_bot(
                bot_id,
                enabled=body.enabled,
                raw_config=body.config,
                make_default=body.make_default,
                clear_secrets=body.clear_secrets,
                lang=lang,
            )
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="BOT_CONFIG_INVALID") from exc
        state_label_loc = (
            t("console.bot.save_state_reloaded", lang=lang)
            if body.enabled and res["hot_reloaded"]
            else t("console.bot.save_state_updated", lang=lang)
        )
        _audit_console_action(
            command="console.bot.save",
            params={"bot_id": bot_id, "enabled": body.enabled, "make_default": body.make_default},
            reason=t(
                "console.audit.bot_save",
                lang=lang,
                bot_id=bot_id,
                state_label=state_label_loc,
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=bot_id,
            title=t("console.bot.save_title", lang=lang),
            summary=t(
                "console.bot.save_summary",
                lang=lang,
                bot_id=bot_id,
                state_label=state_label_loc,
            ),
        )
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/test")
    async def post_bot_test(request: Request, bot_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await orchestrator.test_bot_connection(bot_id, lang=lang)
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/greet")
    async def post_bot_greet(
        request: Request,
        bot_id: str,
        body: BotGreetRequest | None = None,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        req = body or BotGreetRequest()
        try:
            res = await orchestrator.greet_bot(
                bot_id,
                prompt=req.prompt,
                speak_on_device=req.speak_on_device,
                node_id=req.node_id,
                timeout_s=req.timeout_s,
                lang=lang,
            )
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/mcp-token")
    async def post_bot_mcp_token(request: Request, bot_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        manifests = orchestrator.scan_all_manifests()
        if bot_id not in manifests:
            raise ConsoleAuthError(
                t("console.common.bot_not_found", lang=lang, bot_id=bot_id),
                status_code=404,
                code="BOT_NOT_FOUND",
            )
        try:
            access_token, ttl_s = store.issue_mcp_access_token(bot_id)
        except RuntimeError as exc:
            raise ConsoleAuthError(
                str(exc), status_code=409, code="MCP_SIGNING_UNAVAILABLE"
            ) from exc
        endpoints = orchestrator.build_network_endpoints()
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "bot_id": bot_id,
                "mcp_url": endpoints["mcp_url"],
                "access_token": access_token,
                "expires_in": ttl_s,
            },
        )

    @router.put("/routing")
    async def put_routing(request: Request, body: RoutingUpdateRequest) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        saved = orchestrator.apply_routing(
            default_bot_id=body.default_bot_id,
            voice_aliases=body.voice_aliases,
        )
        return JSONResponse(status_code=200, content={"ok": True, **saved})

    @router.get("/devices")
    async def get_devices(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content={"devices": orchestrator.list_devices_view()},
        )

    @router.post("/devices/provision")
    async def post_device_provision(
        request: Request,
        body: DeviceProvisionRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        resolved_device_name = (
            body.device_name.strip()
            if isinstance(body.device_name, str) and body.device_name.strip()
            else t("console.common.default_device_name", lang=lang)
        )
        try:
            payload = orchestrator.provision_device(
                device_name=resolved_device_name,
                mode=body.mode,
                board_id=body.board_id,
                device_id=body.device_id,
                default_bot_id=body.default_bot_id,
                lang=lang,
            )
        except ValueError as exc:
            raise ConsoleAuthError(
                str(exc), status_code=400, code="INVALID_PROVISION_MODE"
            ) from exc
        _audit_console_action(
            command="console.device.provision",
            params={
                "node_id": payload["device_id"],
                "device_name": payload["device_name"],
                "mode": body.mode,
            },
            reason=t(
                "console.audit.device_provision",
                lang=lang,
                device_name=payload["device_name"],
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="device",
            node_id=payload["device_id"],
            title=t("console.device.provision_title", lang=lang),
            summary=t(
                "console.device.provision_summary",
                lang=lang,
                device_name=payload["device_name"],
                mode=body.mode,
            ),
        )
        return JSONResponse(status_code=200, content=payload)

    @router.put("/devices/{node_id}")
    async def put_device(
        request: Request,
        node_id: str,
        body: DeviceUpdateRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                t("console.common.device_not_found", lang=lang, node_id=node_id),
                status_code=404,
                code="DEVICE_NOT_FOUND",
            )
        if body.allowed_bots is not None or body.allowed_bots_restricted is not None:
            try:
                updated_auth_dev = runtime.core.router.set_node_allowed_bots(
                    node_id,
                    body.allowed_bots,
                    restricted=body.allowed_bots_restricted,
                )
            except Exception as exc:  # noqa: BLE001
                raise ConsoleAuthError(
                    str(exc),
                    status_code=400,
                    code="DEVICE_AUTH_UPDATE_FAILED",
                ) from exc
            store.set_node_default_bot(node_id, updated_auth_dev.active_bot_id)
        if body.active_bot_id is not None:
            switch_res = runtime.core.router.switch_bot(
                node_id, body.active_bot_id, reason="console"
            )
            if not switch_res.ok:
                raise ConsoleAuthError(
                    switch_res.error or t("console.device.switch_bot_failed", lang=lang),
                    status_code=400,
                    code="BOT_SWITCH_FAILED",
                )
            runtime.core.clear_voice_switch_prev(node_id)
            store.set_node_default_bot(node_id, body.active_bot_id)
        if body.dnd_enabled is not None:
            runtime.core.registry.set_dnd(node_id, body.dnd_enabled)
        if body.camera_authorized is not None:
            runtime.core.registry.set_camera_authorized(node_id, body.camera_authorized)
            current_allowed = set(runtime.config.camera_authorized_nodes)
            if body.camera_authorized:
                current_allowed.add(node_id)
            else:
                current_allowed.discard(node_id)
            orchestrator.apply_security_policy(camera_authorized_nodes=sorted(current_allowed))

        refreshed = next(
            (d for d in orchestrator.list_devices_view() if d["node_id"] == node_id),
            None,
        )
        return JSONResponse(status_code=200, content={"ok": True, "device": refreshed})

    @router.delete("/devices/{node_id}")
    async def delete_device(request: Request, node_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        removed = runtime.core.registry.unregister(node_id, reason="console_unpaired")
        removed_pending = store.remove_pending_device(node_id)
        if removed is None and not removed_pending:
            raise ConsoleAuthError(
                t("console.common.device_not_found", lang=lang, node_id=node_id),
                status_code=404,
                code="DEVICE_NOT_FOUND",
            )
        runtime.token_service.revoke_device_tokens(node_id)
        store.set_node_default_bot(node_id, None)
        runtime.core.clear_wardrobe_cache(node_id)
        _audit_console_action(
            command="console.device.unpair",
            params={"node_id": node_id},
            reason=t("console.audit.device_unpair", lang=lang),
        )
        stream.record_and_broadcast_sync(
            event_type="device",
            node_id=node_id,
            title=t("console.device.unpair_title", lang=lang),
            summary=t("console.device.unpair_summary", lang=lang, node_id=node_id),
        )
        return JSONResponse(status_code=200, content={"ok": True, "node_id": node_id})

    def _resolve_device_stream_base(request: Request, node_id: str | None = None) -> str | None:
        # 1. 最高优先：物理设备 WebSocket 握手已实证可达的非回环局域网基址
        if node_id:
            dev_base = runtime.core.get_node_http_base(node_id)
            if dev_base and not runtime.core.is_loopback_http_url(dev_base):
                return dev_base
        # 2. 其次：mDNS 广播器探测到的非回环局域网地址
        if mdns_broadcaster is not None:
            lan_u = str(mdns_broadcaster.status().lan_url or "").strip().rstrip("/")
            if lan_u.startswith(("http://", "https://")) and not runtime.core.is_loopback_http_url(
                lan_u
            ):
                return lan_u
        # 3. 再次：当前控制台请求的非回环局域网地址（严禁将 127.0.0.1 / ::1 下发给远端硬件）
        req_base = str(request.base_url).rstrip("/")
        host_name = (request.url.hostname or "").strip().lower()
        if (
            host_name
            and host_name not in {"testserver", "localhost", "127.0.0.1", "::1", "0.0.0.0"}
            and not runtime.core.is_loopback_http_url(req_base)
        ):
            return req_base
        # 4. 最终回退：由中枢按网卡自动探测局域网 IPv4（仅纯本地环回测试才回落 127.0.0.1）
        return runtime.core.resolve_wardrobe_stream_base_url(node_id)

    @router.get("/wardrobe/catalog")
    async def get_wardrobe_catalog_api(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content={"ok": True, **runtime.core.get_wardrobe_catalog_view(lang=lang)},
        )

    @router.get("/wardrobe/outfits/{outfit_id}/cover")
    async def get_wardrobe_outfit_cover(request: Request, outfit_id: str) -> Response:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        try:
            clean_id = validate_outfit_id(outfit_id)
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="INVALID_OUTFIT_ID") from exc
        rec = runtime.core.wardrobe_store.get_outfit(clean_id)
        if rec is None or not rec.cover_path or not Path(rec.cover_path).is_file():
            raise ConsoleAuthError(
                t("console.wardrobe.cover_not_found", lang=lang, outfit_id=clean_id),
                status_code=404,
                code="OUTFIT_COVER_NOT_FOUND",
            )
        resp = FileResponse(
            path=Path(rec.cover_path),
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=120"},
        )
        return _apply_security_headers(resp)

    @router.delete("/wardrobe/outfits/{outfit_id}")
    async def delete_wardrobe_custom_outfit(request: Request, outfit_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            deleted = runtime.core.wardrobe_store.delete_custom_outfit(outfit_id)
        except ValueError as exc:
            err_text = str(exc)
            err_lower = err_text.lower()
            is_builtin_err = (
                "内置" in err_text
                or "built-in" in err_lower
                or "builtin" in err_lower
            )
            msg = (
                t("console.wardrobe.builtin_delete_forbidden", lang=lang)
                if is_builtin_err
                else err_text
            )
            raise ConsoleAuthError(
                msg, status_code=400, code="OUTFIT_DELETE_FORBIDDEN"
            ) from exc
        if not deleted:
            raise ConsoleAuthError(
                t("console.wardrobe.custom_not_found", lang=lang, outfit_id=outfit_id),
                status_code=404,
                code="OUTFIT_NOT_FOUND",
            )
        await runtime.core._broadcast_wardrobe_catalog_online()
        return JSONResponse(status_code=200, content={"ok": True, "deleted": outfit_id})

    @router.post("/wardrobe/custom")
    async def post_wardrobe_custom_outfit(
        request: Request,
        body: WardrobeCustomRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        try:
            res = await runtime.core.submit_custom_wardrobe_outfit(
                prompt=body.prompt,
                name_zh=body.name_zh,
                name_en=body.name_en,
                node_id=body.node_id,
                auto_install=bool(body.auto_install),
                base_url=_resolve_device_stream_base(request, body.node_id),
                lang=lang,
            )
        except CoreError as exc:
            raise ConsoleAuthError(exc.message, status_code=400, code=str(exc.code)) from exc
        return JSONResponse(status_code=200, content=res)

    @router.get("/wardrobe/jobs")
    async def get_wardrobe_jobs(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "jobs": runtime.core.wardrobe_studio.list_jobs(limit=25, lang=lang),
            },
        )

    @router.get("/wardrobe/auto-rules")
    async def get_wardrobe_auto_rules(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "auto_rules": runtime.core.wardrobe_store.get_auto_rules().to_dict(),
            },
        )

    @router.put("/wardrobe/auto-rules")
    async def put_wardrobe_auto_rules(
        request: Request,
        body: WardrobeAutoRulesRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        patch = body.model_dump(exclude={"apply_now"}, exclude_none=True)
        res = await runtime.core.update_wardrobe_auto_rules(
            patch,
            apply_now=bool(body.apply_now),
            base_url=_resolve_device_stream_base(request),
        )
        return JSONResponse(status_code=200, content=res)

    @router.get("/devices/{node_id}/wardrobe")
    async def get_device_wardrobe(request: Request, node_id: str) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                t("console.common.device_not_found", lang=lang, node_id=node_id),
                status_code=404,
                code="DEVICE_NOT_FOUND",
            )
        state, source = await runtime.core.sync_wardrobe_state(node_id, timeout_s=0.45, lang=lang)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "node_id": node_id,
                "online": bool(dev.online),
                "wardrobe": state,
                "summary": describe_wardrobe(state, lang=lang),
                "source": source,
            },
        )

    @router.put("/devices/{node_id}/wardrobe")
    async def put_device_wardrobe(
        request: Request,
        node_id: str,
        body: WardrobeUpdateRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                t("console.common.device_not_found", lang=lang, node_id=node_id),
                status_code=404,
                code="DEVICE_NOT_FOUND",
            )
        try:
            res = await runtime.core.mcp_set_wardrobe(
                node_id=node_id,
                bot_id=dev.active_bot_id
                or runtime.core.router.get_active_bot(node_id)
                or "console",
                outfit_id=body.outfit_id,
                custom_prompt=body.custom_prompt,
                effect=body.effect,
                auto_enabled=body.auto_enabled,
                clear_all=bool(body.clear_all),
                user_request="console_wardrobe_update",
                base_url=_resolve_device_stream_base(request, node_id),
                lang=lang,
            )
        except SecurityPolicyError as exc:
            raise ConsoleAuthError(
                exc.message,
                status_code=409 if not dev.online else 403,
                code=str(exc.mcp_code),
            ) from exc
        except CoreError as exc:
            raise ConsoleAuthError(
                exc.message,
                status_code=400,
                code=str(exc.code),
            ) from exc
        return JSONResponse(status_code=200, content=res)

    @router.get("/security/policy")
    async def get_security_policy(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(status_code=200, content=orchestrator.get_security_policy())

    @router.put("/security/policy")
    async def put_security_policy(
        request: Request,
        body: SecurityPolicyUpdateRequest,
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        policy = orchestrator.apply_security_policy(
            dnd_enabled=body.dnd_enabled,
            quiet_hours=body.quiet_hours,
            approval_timeout_s=body.approval_timeout_s,
            camera_authorized_nodes=body.camera_authorized_nodes,
            require_physical_for_high_risk=body.require_physical_for_high_risk,
            require_approval_for_camera=body.require_approval_for_camera,
        )
        dnd_label_loc = (
            t("console.security.dnd_on", lang=lang)
            if policy["dnd_enabled"]
            else t("console.security.dnd_off", lang=lang)
        )
        cam_count = len(policy["camera_authorized_nodes"])
        _audit_console_action(
            command="console.security.policy_update",
            params={
                "dnd_enabled": policy["dnd_enabled"],
                "approval_timeout_s": policy["approval_timeout_s"],
                "camera_authorized_count": cam_count,
            },
            reason=t(
                "console.audit.security_policy",
                lang=lang,
                dnd_label=dnd_label_loc,
                cam_count=cam_count,
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title=t("console.security.policy_title", lang=lang),
            summary=t(
                "console.security.policy_summary",
                lang=lang,
                dnd_label=dnd_label_loc,
                cam_count=cam_count,
            ),
        )
        return JSONResponse(status_code=200, content={"ok": True, "policy": policy})

    @router.get("/security/audit")
    async def get_security_audit(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        bot_id: str | None = Query(default=None),
        node_id: str | None = Query(default=None),
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        raw_rows = runtime.core.ledger.query(limit=2000, descending=True)
        filtered: list[dict[str, Any]] = []
        bot_kw = (bot_id or "").strip().lower()
        node_kw = (node_id or "").strip().lower()
        for row in raw_rows:
            entry = redact_value(
                row.to_jsonl_dict() if hasattr(row, "to_jsonl_dict") else dict(row)
            )
            params = entry.get("params_summary") or {}
            if bot_kw and bot_kw not in f"{entry.get('command', '')} {params}".lower():
                continue
            if node_kw and node_kw not in f"{entry.get('command', '')} {params}".lower():
                continue
            filtered.append(entry)
        page = filtered[offset : offset + limit]
        return JSONResponse(
            status_code=200,
            content={"entries": page, "total": len(filtered)},
        )

    @router.post("/security/audit/verify")
    async def post_security_audit_verify(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        res = runtime.core.ledger.verify()
        if not res.ok and res.reason == "ledger_path_missing":
            return JSONResponse(
                status_code=200,
                content={
                    "ok": True,
                    "checked_entries": 0,
                    "detail": t("console.security.audit_empty", lang=lang),
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "ok": bool(res.ok),
                "checked_entries": int(res.row_count),
                "detail": (
                    t("console.security.audit_ok", lang=lang)
                    if res.ok
                    else str(res.reason or t("console.security.audit_failed", lang=lang))
                ),
            },
        )

    @router.post("/diagnostics/run")
    async def post_diagnostics(request: Request) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
            lang=lang,
        )
        report = await orchestrator.run_diagnostics(lang=lang)
        return JSONResponse(status_code=200, content=report)

    @router.get("/stream/history")
    async def get_stream_history(
        request: Request,
        limit: int = Query(default=40, ge=1, le=200),
    ) -> JSONResponse:
        lang = resolve_request_lang(request)
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled(), lang=lang)
        return JSONResponse(
            status_code=200,
            content={"events": stream.get_history(limit=limit, lang=lang)},
        )

    @router.websocket("/stream")
    async def ws_console_stream(websocket: WebSocket) -> None:
        client_ip = websocket.client.host if websocket.client else "127.0.0.1"
        if not _remote_enabled():
            if request_has_forwarded_public_origin(websocket) or not is_local_or_private_ip(
                client_ip
            ):
                await websocket.close(code=4403)
                return
        # 统一经由 auth.get_session 校验会话存在性、过期驱逐与常量时间比对
        if auth.get_session(websocket) is None:
            await websocket.close(code=4401)
            return

        lang = resolve_request_lang(websocket)
        await websocket.accept()
        await stream.register_client(websocket, lang=lang)
        try:
            for item in stream.get_history(limit=20, lang=lang):
                await websocket.send_json(item)
            while True:
                # 维持轻量心跳，同时支持在线无断连切语控制帧 {"type": "set_lang", "lang": "en"}
                raw_msg = await websocket.receive_text()
                try:
                    ctrl = json.loads(raw_msg)
                except ValueError:
                    continue
                if (
                    isinstance(ctrl, dict)
                    and ctrl.get("type") == "set_lang"
                    and isinstance(ctrl.get("lang"), str)
                    and ctrl["lang"].strip()
                ):
                    lang = await stream.update_client_lang(websocket, ctrl["lang"])
        except WebSocketDisconnect:
            pass
        finally:
            await stream.unregister_client(websocket)

    app.include_router(router)
    app.include_router(
        build_evolution_router(
            core=runtime.core,
            auth=auth,
            remote_enabled=_remote_enabled,
        )
    )

    # 挂载受控静态前端（优先渲染现代控制台 console-dist/index.html，
    # 缺失时回退至 web/console.html；/flasher 保留刷机台）
    if web_dir is not None and web_dir.is_dir():
        resolved_web_root = web_dir.resolve()
        resolved_fw_root = (resolved_web_root / "firmware").resolve()
        resolved_console_dist = (resolved_web_root.parent / "console-dist").resolve()
        resolved_console_assets = (resolved_console_dist / "console-assets").resolve()

        def _check_remote_static_gate(request: Request) -> JSONResponse | None:
            if not _remote_enabled():
                if request_has_forwarded_public_origin(request) or not is_local_or_private_ip(
                    extract_client_ip(request)
                ):
                    lang = resolve_request_lang(request)
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "CONSOLE_REMOTE_DISABLED",
                            "message": t("console.auth.remote_disabled_static", lang=lang),
                        },
                    )
            return None

        def _serve_web_file(
            rel_path: str,
            *,
            base_root: Path | None = None,
            allowed_exts: frozenset[str] = _ALLOWED_STATIC_EXTENSIONS,
            lang: str | None = None,
        ) -> Response:
            root = (base_root or resolved_web_root).resolve()
            clean_rel = rel_path.lstrip("/")
            if not clean_rel:
                return JSONResponse(
                    status_code=404,
                    content={"detail": t("console.common.not_found_resource", lang=lang)},
                )
            candidate = (root / clean_rel).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return JSONResponse(
                    status_code=404,
                    content={"detail": t("console.common.not_found_resource", lang=lang)},
                )
            rel_parts = candidate.relative_to(root).parts
            if root == resolved_web_root and rel_parts and rel_parts[0] == "tests":
                return JSONResponse(
                    status_code=403,
                    content={"detail": t("console.common.forbidden_tests_dir", lang=lang)},
                )
            ext = candidate.suffix.lower()
            if ext not in allowed_exts:
                return JSONResponse(
                    status_code=403,
                    content={"detail": t("console.common.forbidden_resource_type", lang=lang)},
                )
            media_type = _EXPLICIT_STATIC_MEDIA_TYPES.get(ext)
            if not media_type:
                guessed, _ = mimetypes.guess_type(str(candidate))
                media_type = guessed or "application/octet-stream"
            resp = FileResponse(candidate, media_type=media_type)
            return _apply_security_headers(resp)

        @app.get("/", include_in_schema=False)
        async def get_console_root(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            lang = resolve_request_lang(request)
            if (resolved_console_dist / "index.html").is_file():
                return _serve_web_file("index.html", base_root=resolved_console_dist, lang=lang)
            target = (
                "console.html" if (resolved_web_root / "console.html").is_file() else "index.html"
            )
            return _serve_web_file(target, lang=lang)

        @app.get("/console-assets/{asset_path:path}", include_in_schema=False)
        async def get_console_dist_asset(request: Request, asset_path: str) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            lang = resolve_request_lang(request)
            if not resolved_console_assets.is_dir():
                return JSONResponse(
                    status_code=404,
                    content={"detail": t("console.common.not_found_console_assets", lang=lang)},
                )
            return _serve_web_file(asset_path, base_root=resolved_console_assets, lang=lang)

        @app.get("/flasher", include_in_schema=False)
        async def get_flasher_page(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            return _serve_web_file("index.html", lang=resolve_request_lang(request))

        @app.get("/avatars", include_in_schema=False)
        async def get_avatars_page(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            return _serve_web_file("avatars.html", lang=resolve_request_lang(request))

        @app.get("/build.json", include_in_schema=False)
        async def get_build_info(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            resp = JSONResponse(
                status_code=200,
                content={"commit": "botbod-local", "version": __version__},
            )
            return _apply_security_headers(resp)

        @app.get("/console/{asset_path:path}", include_in_schema=False)
        async def get_console_asset(request: Request, asset_path: str) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            lang = resolve_request_lang(request)
            return _serve_web_file(asset_path, lang=lang)

        @app.get("/firmware/{asset_path:path}", include_in_schema=False)
        async def get_firmware_asset(request: Request, asset_path: str) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            lang = resolve_request_lang(request)
            if not resolved_fw_root.is_dir():
                return JSONResponse(
                    status_code=404,
                    content={"detail": t("console.common.not_found_firmware_dir", lang=lang)},
                )
            return _serve_web_file(
                asset_path,
                base_root=resolved_fw_root,
                allowed_exts=_ALLOWED_FIRMWARE_EXTENSIONS,
                lang=lang,
            )

        @app.get("/favicon.ico", include_in_schema=False)
        async def get_favicon_ico(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            lang = resolve_request_lang(request)
            if (resolved_web_root / "favicon.ico").is_file():
                return _serve_web_file("favicon.ico", lang=lang)
            return _serve_web_file("favicon.svg", lang=lang)

        # 同时为 console.html / index.html / avatars.html 相对路径引用提供受控白名单根级静态资源访问
        for filename in (
            "console.html",
            "index.html",
            "avatars.html",
            "favicon.svg",
            "boards.json",
            "console-styles.css",
            "avatars-gallery.css",
            "i18n-core.js",
            "console-i18n.js",
            "avatars-i18n.js",
            "console-api.js",
            "console-app.js",
            "avatars-gallery.js",
            "i18n.js",
            "flasher-core.js",
            "flasher-hooks.js",
            "manifest-loader.js",
            "manifest-validator.js",
            "botbod-provisioning.js",
            "device-settings.js",
            "paced-serial.js",
            "token-memory.js",
            "version-read.js",
        ):

            def _make_handler(fname: str):
                async def _asset_handler(request: Request) -> Response:
                    denied = _check_remote_static_gate(request)
                    if denied is not None:
                        return denied
                    return _serve_web_file(fname, lang=resolve_request_lang(request))

                return _asset_handler

            app.add_api_route(
                f"/{filename}",
                _make_handler(filename),
                methods=["GET"],
                include_in_schema=False,
            )

    return ConsoleHandle(
        store=store,
        auth=auth,
        orchestrator=orchestrator,
        stream=stream,
    )
