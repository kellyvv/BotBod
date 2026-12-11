"""BotBod 统一可视化控制台后端路由与受控静态前端承载模块。"""

from __future__ import annotations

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
from botbod_hub.console.hot_reload import ConsoleOrchestrator
from botbod_hub.console.stream import ConsoleEventStream
from botbod_hub.console.tunnel_manager import PublicTunnelManager
from botbod_hub.core.errors import CoreError
from botbod_hub.core.wardrobe import describe_wardrobe_zh, validate_outfit_id
from botbod_hub.network.mdns import MdnsBroadcaster
from botbod_hub.security.errors import SecurityPolicyError
from botbod_hub.security.redaction import mask_secrets, redact_value

_ALLOWED_STATIC_EXTENSIONS = frozenset(
    {".html", ".js", ".css", ".json", ".svg", ".png", ".ico", ".woff2"}
)
_EXPLICIT_STATIC_MEDIA_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".bin": "application/octet-stream",
}
_ALLOWED_FIRMWARE_EXTENSIONS = frozenset({".json", ".bin"})


class BootstrapInitRequest(BaseModel):
    hub_name: str = Field(default="我的 BotBod 中枢", min_length=1, max_length=64)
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
    text: str = Field(default="你好，BotBod 语音通道已准备就绪。", min_length=1, max_length=240)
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


class BotGreetRequest(BaseModel):
    prompt: str = Field(
        default="你好！请用一句简短友好的中文向你的桌面硬件主人打个招呼。",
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
    device_name: str = Field(default="我的 BotBod 设备", min_length=1, max_length=64)
    board_id: str | None = Field(default=None, max_length=64)
    device_id: str | None = Field(default=None, max_length=64)
    default_bot_id: str | None = Field(default=None, max_length=64)
    mode: str = Field(
        default="usb_serial",
        pattern="^(usb_serial|bbp_lite|ble_companion|wifi_softap)$",
    )


class DeviceUpdateRequest(BaseModel):
    active_bot_id: str | None = Field(default=None, max_length=64)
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


def _validate_public_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ConsoleAuthError(
            "公网或自定义回调地址必须以 https:// 或 http:// 开头",
            status_code=400,
            code="INVALID_PUBLIC_URL",
        )
    if any(ch in cleaned for ch in (" ", "\r", "\n", "\t", "@", '"', "'")):
        raise ConsoleAuthError(
            "公网回调地址包含非法字符或内嵌账号凭据",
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
        auth.enforce_access_boundary(request, remote_console_enabled=_remote_enabled())
        state = store.get_state_copy()
        sess = auth.get_session(request)
        return JSONResponse(
            status_code=200,
            content={
                "initialized": store.is_initialized(),
                "auto_bootstrapped": store.auto_bootstrapped,
                "version": __version__,
                "hub_name": state.get("hub_name") or "我的 BotBod 中枢",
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
        auth.enforce_access_boundary(
            request,
            remote_console_enabled=False,
            require_loopback=True,
        )
        if store.is_initialized():
            raise ConsoleAuthError(
                "中枢已完成初始化，禁止重复执行免密初始化",
                status_code=409,
                code="ALREADY_INITIALIZED",
            )
        clean_public = _validate_public_url(body.public_base_url)
        pwd_hash = hash_admin_password(body.admin_password)
        state = store.mark_initialized(
            hub_name=body.hub_name,
            admin_password_hash=pwd_hash,
            network_mode=body.network_mode,
            public_base_url=clean_public,
        )
        session = auth.create_session(extract_client_ip(request))
        _audit_console_action(
            command="console.bootstrap.init",
            params={"hub_name": state["hub_name"], "network_mode": body.network_mode},
            reason="中枢完成首次初始化并建立管理员口令",
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="中枢完成首次引导初始化",
            summary=f"中枢“{state['hub_name']}”已建立本地管理员口令与加密底座",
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
        auth.enforce_access_boundary(request, remote_console_enabled=_remote_enabled())
        if not store.is_initialized():
            raise ConsoleAuthError(
                "中枢尚未完成首次初始化，请先完成 3 步引导向导",
                status_code=409,
                code="NOT_INITIALIZED",
            )
        client_ip = extract_client_ip(request)
        auth.check_rate_limit(client_ip)
        if not verify_admin_password(body.password, store.get_admin_password_hash()):
            auth.record_login_failure(client_ip)
            raise ConsoleAuthError("管理员解锁口令不正确", status_code=401, code="INVALID_PASSWORD")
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        auth.revoke_session(request)
        resp = JSONResponse(status_code=200, content={"ok": True})
        auth.clear_session_cookie(resp)
        return resp

    @router.get("/overview")
    async def get_overview(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        state = store.get_state_copy()
        tunnel_st = orchestrator.get_tunnel_status()
        endpoints = tunnel_st["endpoints"]
        bots_payload = orchestrator.list_bot_cards()
        devices = orchestrator.list_devices_view()
        sec_policy = orchestrator.get_security_policy()
        media_view = orchestrator.get_media_config_view()
        enabled_bots = sum(1 for b in bots_payload["bots"] if b["enabled"])
        online_devices = sum(1 for d in devices if d["online"])
        return JSONResponse(
            status_code=200,
            content={
                "hub_name": state.get("hub_name") or "我的 BotBod 中枢",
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
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(status_code=200, content=orchestrator.get_tunnel_status())

    @router.post("/network/tunnel/start")
    async def post_network_tunnel_start(
        request: Request,
        body: TunnelStartRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        clean_public = (
            _validate_public_url(body.public_base_url) if body.public_base_url is not None else None
        )
        try:
            st = await orchestrator.start_public_tunnel(
                mode=body.mode,
                public_base_url=clean_public,
                tunnel_token=body.tunnel_token,
                wait_timeout_s=body.wait_timeout_s,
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
            reason=f"启动公网隧道（模式：{body.mode}，状态：{st['state']}）",
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="一键公网隧道状态更新",
            summary=st["public_base_url"]
            or st["last_error"]
            or f"隧道模式 {body.mode} 当前状态：{st['state']}",
        )
        return JSONResponse(status_code=200, content={"ok": st["state"] != "error", **st})

    @router.post("/network/tunnel/stop")
    async def post_network_tunnel_stop(
        request: Request,
        body: TunnelStopRequest | None = None,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        reset_lan = bool(body.reset_to_lan) if body is not None else False
        st = await orchestrator.stop_public_tunnel(reset_to_lan=reset_lan)
        _audit_console_action(
            command="console.network.tunnel_stop",
            params={"reset_to_lan": reset_lan},
            reason="停止一键托管公网隧道",
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="公网隧道已停止",
            summary="已切换回纯局域网模式" if reset_lan else "已停止本机托管公网隧道进程",
        )
        return JSONResponse(status_code=200, content={"ok": True, **st})

    @router.post("/mcp/onboarding")
    async def post_mcp_onboarding(
        request: Request,
        body: McpOnboardingRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            bundle = orchestrator.build_mcp_onboarding(
                target=body.target,
                token_mode=body.token_mode,
                bot_id=body.bot_id,
                rotate_static=body.rotate_static,
                ttl_s=body.ttl_s,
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
            reason=f"生成 {body.target} 一键 MCP 接入话术包（令牌模式：{body.token_mode}）",
        )
        return JSONResponse(status_code=200, content=bundle)

    @router.put("/network/tunnel")
    async def put_network_tunnel(request: Request, body: TunnelUpdateRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        clean_public = (
            _validate_public_url(body.public_base_url) if body.public_base_url is not None else None
        )
        effective_public = (
            clean_public
            if clean_public is not None
            else str(store.get_state_copy().get("network", {}).get("public_base_url") or "")
        )
        if body.mode == "named_tunnel" and not effective_public.startswith("https://"):
            raise ConsoleAuthError(
                "选择固定域名隧道时必须填写有效的 https:// 公网根地址",
                status_code=400,
                code="MISSING_PUBLIC_BASE_URL",
            )
        if body.mode == "lan":
            await orchestrator.stop_public_tunnel(reset_to_lan=False)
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
            reason="更新中枢网络接入与公网回调配置",
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="网络与公网隧道配置已更新",
            summary=f"当前网络模式：{updated_net['mode']}",
        )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "network": updated_net,
                "endpoints": orchestrator.build_network_endpoints(),
                "tunnel": orchestrator.get_tunnel_status(),
            },
        )

    @router.get("/media")
    async def get_media(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(status_code=200, content=orchestrator.get_media_config_view())

    @router.put("/media")
    async def put_media(request: Request, body: MediaUpdateRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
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
            reason=(
                f"热更新开源语音引擎（STT={updated['stt_engine']}，TTS={updated['tts_engine']}）"
            ),
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="语音引擎已热切换生效",
            summary=f"STT: {updated['stt_engine']} · TTS: {updated['tts_engine']}",
        )
        return JSONResponse(status_code=200, content={"ok": True, "media": updated})

    @router.post("/media/test-tts")
    async def post_media_test_tts(request: Request, body: TestTtsRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            resp_payload = await orchestrator.test_tts_output(
                text=body.text,
                target=body.target,
                node_id=body.node_id,
                voice_id=body.voice_id,
                volume_pct=body.volume_pct,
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
                    "detail": (
                        "当前语音服务未就绪（可切换开源离线或演示模式体验）："
                        f"{mask_secrets(str(exc))}"
                    ),
                },
            )

    @router.get("/northbridge/recipes")
    async def get_northbridge_recipes(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(status_code=200, content=orchestrator.get_northbridge_recipes_catalog())

    @router.get("/northbridge/discover")
    async def get_northbridge_discover(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        res = await orchestrator.discover_local_bots()
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/northbridge/sniff")
    async def post_northbridge_sniff(request: Request, body: BotSniffRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            res = await orchestrator.sniff_bot_url(body.url, api_key=body.api_key)
        except Exception as exc:  # noqa: BLE001
            raise ConsoleAuthError(
                mask_secrets(str(exc)), status_code=400, code="SNIFF_INVALID_URL"
            ) from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.get("/bots")
    async def get_bots(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(status_code=200, content=orchestrator.list_bot_cards())

    @router.post("/bots")
    async def post_create_bot(request: Request, body: BotCreateRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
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
            reason=f"通过控制台新增 Bot {body.bot_id}（来源：{source_label}）",
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=body.bot_id,
            title="已新增接入 Bot",
            summary=f"{body.display_name}（{body.bot_id}）已创建",
        )
        return JSONResponse(status_code=201, content=redact_value(res))

    @router.delete("/bots/{bot_id}")
    async def delete_bot(request: Request, bot_id: str) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            res = await orchestrator.delete_custom_bot(bot_id)
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="BOT_DELETE_DENIED") from exc
        _audit_console_action(
            command="console.bot.delete",
            params={"bot_id": bot_id},
            reason=f"删除自定义 Bot {bot_id}",
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=bot_id,
            title="已移除自定义 Bot",
            summary=f"自定义智能体 {bot_id} 已卸载并清除配置",
        )
        return JSONResponse(status_code=200, content=res)

    @router.put("/bots/{bot_id}")
    async def put_bot(request: Request, bot_id: str, body: BotSaveRequest) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            res = await orchestrator.save_and_reload_bot(
                bot_id,
                enabled=body.enabled,
                raw_config=body.config,
                make_default=body.make_default,
                clear_secrets=body.clear_secrets,
            )
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="BOT_CONFIG_INVALID") from exc
        state_label = "启用并热生效" if body.enabled and res["hot_reloaded"] else "更新配置"
        _audit_console_action(
            command="console.bot.save",
            params={"bot_id": bot_id, "enabled": body.enabled, "make_default": body.make_default},
            reason=f"保存智能体 {bot_id} 配置并{state_label}",
        )
        stream.record_and_broadcast_sync(
            event_type="bot",
            bot_id=bot_id,
            title="智能体配置已保存",
            summary=f"{bot_id} 已{state_label}",
        )
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/test")
    async def post_bot_test(request: Request, bot_id: str) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            res = await orchestrator.test_bot_connection(bot_id)
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/greet")
    async def post_bot_greet(
        request: Request,
        bot_id: str,
        body: BotGreetRequest | None = None,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        req = body or BotGreetRequest()
        try:
            res = await orchestrator.greet_bot(
                bot_id,
                prompt=req.prompt,
                speak_on_device=req.speak_on_device,
                node_id=req.node_id,
                timeout_s=req.timeout_s,
            )
        except KeyError as exc:
            raise ConsoleAuthError(str(exc), status_code=404, code="BOT_NOT_FOUND") from exc
        return JSONResponse(status_code=200, content=redact_value(res))

    @router.post("/bots/{bot_id}/mcp-token")
    async def post_bot_mcp_token(request: Request, bot_id: str) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        manifests = orchestrator.scan_all_manifests()
        if bot_id not in manifests:
            raise ConsoleAuthError(f"未找到适配器 {bot_id}", status_code=404, code="BOT_NOT_FOUND")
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        saved = orchestrator.apply_routing(
            default_bot_id=body.default_bot_id,
            voice_aliases=body.voice_aliases,
        )
        return JSONResponse(status_code=200, content={"ok": True, **saved})

    @router.get("/devices")
    async def get_devices(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(
            status_code=200,
            content={"devices": orchestrator.list_devices_view()},
        )

    @router.post("/devices/provision")
    async def post_device_provision(
        request: Request,
        body: DeviceProvisionRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            payload = orchestrator.provision_device(
                device_name=body.device_name,
                mode=body.mode,
                board_id=body.board_id,
                device_id=body.device_id,
                default_bot_id=body.default_bot_id,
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
            reason=f"为硬件 {payload['device_name']} 签发配网凭据",
        )
        stream.record_and_broadcast_sync(
            event_type="device",
            node_id=payload["device_id"],
            title="已生成新硬件配网凭据",
            summary=f"设备“{payload['device_name']}”（模式：{body.mode}）等待连线激活",
        )
        return JSONResponse(status_code=200, content=payload)

    @router.put("/devices/{node_id}")
    async def put_device(
        request: Request,
        node_id: str,
        body: DeviceUpdateRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                f"未找到设备 {node_id}", status_code=404, code="DEVICE_NOT_FOUND"
            )
        if body.active_bot_id is not None:
            switch_res = runtime.core.router.switch_bot(
                node_id, body.active_bot_id, reason="console"
            )
            if not switch_res.ok:
                raise ConsoleAuthError(
                    switch_res.error or "切换设备默认智能体失败",
                    status_code=400,
                    code="BOT_SWITCH_FAILED",
                )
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        removed = runtime.core.registry.unregister(node_id, reason="console_unpaired")
        removed_pending = store.remove_pending_device(node_id)
        if removed is None and not removed_pending:
            raise ConsoleAuthError(
                f"未找到设备 {node_id}", status_code=404, code="DEVICE_NOT_FOUND"
            )
        runtime.token_service.revoke_device_tokens(node_id)
        store.set_node_default_bot(node_id, None)
        runtime.core.clear_wardrobe_cache(node_id)
        _audit_console_action(
            command="console.device.unpair",
            params={"node_id": node_id},
            reason="在控制台解除硬件绑定并吊销关联令牌",
        )
        stream.record_and_broadcast_sync(
            event_type="device",
            node_id=node_id,
            title="已解除硬件绑定",
            summary=f"设备 {node_id} 已从注册表移除",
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
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(
            status_code=200,
            content={"ok": True, **runtime.core.get_wardrobe_catalog_view()},
        )

    @router.get("/wardrobe/outfits/{outfit_id}/cover")
    async def get_wardrobe_outfit_cover(request: Request, outfit_id: str) -> Response:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        try:
            clean_id = validate_outfit_id(outfit_id)
        except ValueError as exc:
            raise ConsoleAuthError(str(exc), status_code=400, code="INVALID_OUTFIT_ID") from exc
        rec = runtime.core.wardrobe_store.get_outfit(clean_id)
        if rec is None or not rec.cover_path or not Path(rec.cover_path).is_file():
            raise ConsoleAuthError(
                f"未找到套装 {clean_id} 的高清定妆封面",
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            deleted = runtime.core.wardrobe_store.delete_custom_outfit(outfit_id)
        except ValueError as exc:
            raise ConsoleAuthError(
                str(exc), status_code=400, code="OUTFIT_DELETE_FORBIDDEN"
            ) from exc
        if not deleted:
            raise ConsoleAuthError(
                f"未找到自定义套装 {outfit_id}",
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        try:
            res = await runtime.core.submit_custom_wardrobe_outfit(
                prompt=body.prompt,
                name_zh=body.name_zh,
                name_en=body.name_en,
                node_id=body.node_id,
                auto_install=bool(body.auto_install),
                base_url=_resolve_device_stream_base(request, body.node_id),
            )
        except CoreError as exc:
            raise ConsoleAuthError(exc.message, status_code=400, code=str(exc.code)) from exc
        return JSONResponse(status_code=200, content=res)

    @router.get("/wardrobe/jobs")
    async def get_wardrobe_jobs(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(
            status_code=200,
            content={"ok": True, "jobs": runtime.core.wardrobe_studio.list_jobs(limit=25)},
        )

    @router.get("/wardrobe/auto-rules")
    async def get_wardrobe_auto_rules(request: Request) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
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
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                f"未找到设备 {node_id}", status_code=404, code="DEVICE_NOT_FOUND"
            )
        state, source = await runtime.core.sync_wardrobe_state(node_id, timeout_s=0.45)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "node_id": node_id,
                "online": bool(dev.online),
                "wardrobe": state,
                "summary": describe_wardrobe_zh(state),
                "source": source,
            },
        )

    @router.put("/devices/{node_id}/wardrobe")
    async def put_device_wardrobe(
        request: Request,
        node_id: str,
        body: WardrobeUpdateRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        dev = runtime.core.registry.get_device(node_id)
        if dev is None:
            raise ConsoleAuthError(
                f"未找到设备 {node_id}", status_code=404, code="DEVICE_NOT_FOUND"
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
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(status_code=200, content=orchestrator.get_security_policy())

    @router.put("/security/policy")
    async def put_security_policy(
        request: Request,
        body: SecurityPolicyUpdateRequest,
    ) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        policy = orchestrator.apply_security_policy(
            dnd_enabled=body.dnd_enabled,
            quiet_hours=body.quiet_hours,
            approval_timeout_s=body.approval_timeout_s,
            camera_authorized_nodes=body.camera_authorized_nodes,
            require_physical_for_high_risk=body.require_physical_for_high_risk,
            require_approval_for_camera=body.require_approval_for_camera,
        )
        dnd_label = "开启" if policy["dnd_enabled"] else "关闭"
        cam_count = len(policy["camera_authorized_nodes"])
        _audit_console_action(
            command="console.security.policy_update",
            params={
                "dnd_enabled": policy["dnd_enabled"],
                "approval_timeout_s": policy["approval_timeout_s"],
                "camera_authorized_count": cam_count,
            },
            reason=f"更新安全主权策略（免打扰：{dnd_label}，拍照白名单：{cam_count} 台）",
        )
        stream.record_and_broadcast_sync(
            event_type="system",
            title="安全主权策略已更新",
            summary=f"免打扰：{dnd_label}，拍照白名单：{cam_count} 台",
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
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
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
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        res = runtime.core.ledger.verify()
        if not res.ok and res.reason == "ledger_path_missing":
            return JSONResponse(
                status_code=200,
                content={
                    "ok": True,
                    "checked_entries": 0,
                    "detail": "审计账本尚未产生记录，当前状态安全洁净",
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "ok": bool(res.ok),
                "checked_entries": int(res.row_count),
                "detail": "审计哈希链完整无篡改"
                if res.ok
                else str(res.reason or "完整性校验未通过"),
            },
        )

    @router.post("/diagnostics/run")
    async def post_diagnostics(request: Request) -> JSONResponse:
        auth.require_authenticated(
            request,
            remote_console_enabled=_remote_enabled(),
            require_csrf=True,
        )
        report = await orchestrator.run_diagnostics()
        return JSONResponse(status_code=200, content=report)

    @router.get("/stream/history")
    async def get_stream_history(
        request: Request,
        limit: int = Query(default=40, ge=1, le=200),
    ) -> JSONResponse:
        auth.require_authenticated(request, remote_console_enabled=_remote_enabled())
        return JSONResponse(
            status_code=200,
            content={"events": stream.get_history(limit=limit)},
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

        await websocket.accept()
        await stream.register_client(websocket)
        try:
            for item in stream.get_history(limit=20):
                await websocket.send_json(item)
            while True:
                # 维持轻量心跳，忽略未知文本帧
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            await stream.unregister_client(websocket)

    app.include_router(router)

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
                    return JSONResponse(
                        status_code=403,
                        content={
                            "code": "CONSOLE_REMOTE_DISABLED",
                            "message": "管理控制台默认仅限本机与家庭局域网访问",
                        },
                    )
            return None

        def _serve_web_file(
            rel_path: str,
            *,
            base_root: Path | None = None,
            allowed_exts: frozenset[str] = _ALLOWED_STATIC_EXTENSIONS,
        ) -> Response:
            root = (base_root or resolved_web_root).resolve()
            clean_rel = rel_path.lstrip("/")
            if not clean_rel:
                return JSONResponse(status_code=404, content={"detail": "未找到页面资源"})
            candidate = (root / clean_rel).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return JSONResponse(status_code=404, content={"detail": "未找到页面资源"})
            rel_parts = candidate.relative_to(root).parts
            if root == resolved_web_root and rel_parts and rel_parts[0] == "tests":
                return JSONResponse(status_code=403, content={"detail": "禁止访问测试目录资源"})
            ext = candidate.suffix.lower()
            if ext not in allowed_exts:
                return JSONResponse(status_code=403, content={"detail": "禁止访问该资源类型"})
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
            if (resolved_console_dist / "index.html").is_file():
                return _serve_web_file("index.html", base_root=resolved_console_dist)
            target = (
                "console.html" if (resolved_web_root / "console.html").is_file() else "index.html"
            )
            return _serve_web_file(target)

        @app.get("/console-assets/{asset_path:path}", include_in_schema=False)
        async def get_console_dist_asset(request: Request, asset_path: str) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            if not resolved_console_assets.is_dir():
                return JSONResponse(status_code=404, content={"detail": "未找到控制台静态资源"})
            return _serve_web_file(asset_path, base_root=resolved_console_assets)

        @app.get("/flasher", include_in_schema=False)
        async def get_flasher_page(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            return _serve_web_file("index.html")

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
            return _serve_web_file(asset_path)

        @app.get("/firmware/{asset_path:path}", include_in_schema=False)
        async def get_firmware_asset(request: Request, asset_path: str) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            if not resolved_fw_root.is_dir():
                return JSONResponse(status_code=404, content={"detail": "未找到固件资源目录"})
            return _serve_web_file(
                asset_path,
                base_root=resolved_fw_root,
                allowed_exts=_ALLOWED_FIRMWARE_EXTENSIONS,
            )

        @app.get("/favicon.ico", include_in_schema=False)
        async def get_favicon_ico(request: Request) -> Response:
            denied = _check_remote_static_gate(request)
            if denied is not None:
                return denied
            if (resolved_web_root / "favicon.ico").is_file():
                return _serve_web_file("favicon.ico")
            return _serve_web_file("favicon.svg")

        # 同时为 console.html 相对路径引用提供受控白名单根级静态资源访问（不与既有 API 路由冲突）
        for filename in (
            "console.html",
            "index.html",
            "favicon.svg",
            "boards.json",
            "console-styles.css",
            "console-i18n.js",
            "console-api.js",
            "console-app.js",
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
                    return _serve_web_file(fname)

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
