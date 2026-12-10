"""BotBod M2-5 远端物理 MCP 服务与 OAuth 2.1 共享测试辅助模块。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from botbod_hub.config import HubConfig, load_config
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import HubEvent
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

ALL_PHYSICAL_SCOPES: tuple[str, ...] = (
    "physical:read",
    "physical:speak",
    "physical:ui",
    "physical:approve",
    "physical:camera",
)
READONLY_SCOPES: tuple[str, ...] = ("physical:read",)


class TokenMintFactory:
    """支持 HS256/RS256/EdDSA 与异常令牌构造的测试 JWT 签发工厂。"""

    def __init__(
        self,
        *,
        algorithm: str = "HS256",
        shared_secret: str = "botbod-mcp-unit-test-secret-0001",
        issuer: str = "https://auth.botbod.invalid",
        audience: str = "botbod-mcp-physical",
    ) -> None:
        self.algorithm = algorithm
        self.shared_secret = shared_secret
        self.issuer = issuer
        self.audience = audience
        self._rsa_private: rsa.RSAPrivateKey | None = None
        self._ed_private: ed25519.Ed25519PrivateKey | None = None
        if algorithm.startswith(("RS", "PS")):
            self._rsa_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        elif algorithm == "EdDSA":
            self._ed_private = ed25519.Ed25519PrivateKey.generate()

    @property
    def verification_key(self) -> str:
        if self._rsa_private is not None:
            return self._rsa_private.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode("ascii")
        if self._ed_private is not None:
            return self._ed_private.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode("ascii")
        return self.shared_secret

    @property
    def _signing_key(self) -> Any:
        if self._rsa_private is not None:
            return self._rsa_private
        if self._ed_private is not None:
            return self._ed_private
        return self.shared_secret

    def mint_token(
        self,
        *,
        scopes: Sequence[str] = ALL_PHYSICAL_SCOPES,
        subject: str = "bot-tester",
        bot_id: str | None = "grok-bot",
        ttl_seconds: int = 3600,
        issued_at: int | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        extra_claims: Mapping[str, Any] | None = None,
    ) -> str:
        now = int(time.time()) if issued_at is None else issued_at
        claims: dict[str, Any] = {
            "iss": self.issuer if issuer is None else issuer,
            "aud": self.audience if audience is None else audience,
            "sub": subject,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": uuid.uuid4().hex,
            "scope": " ".join(scopes),
            "scopes": list(scopes),
        }
        if bot_id is not None:
            claims["bot_id"] = bot_id
        if extra_claims:
            claims.update(extra_claims)
        return jwt.encode(claims, self._signing_key, algorithm=self.algorithm)

    def mint_readonly_token(
        self, *, subject: str = "bot-readonly", bot_id: str | None = "grok-bot"
    ) -> str:
        return self.mint_token(scopes=READONLY_SCOPES, subject=subject, bot_id=bot_id)

    def mint_expired_token(
        self,
        *,
        scopes: Sequence[str] = ALL_PHYSICAL_SCOPES,
        bot_id: str | None = "grok-bot",
    ) -> str:
        now = int(time.time())
        return self.mint_token(
            scopes=scopes,
            bot_id=bot_id,
            issued_at=now - 1200,
            ttl_seconds=60,
        )

    def mint_forged_token(self, *, bot_id: str | None = "grok-bot") -> str:
        valid = self.mint_token(bot_id=bot_id)
        h, p, sig = valid.split(".")
        tampered = ("A" if not sig.startswith("A") else "B") + sig[1:]
        return f"{h}.{p}.{tampered}"


def build_isolated_config(
    tmp_path: Path,
    *,
    oauth_public_key: str | None = None,
    oauth_shared_secret: str | None = None,
    approval_timeout_s: float = 0.5,
    camera_authorized_nodes: tuple[str, ...] = (),
    max_volume_pct: int = 85,
    card_rate_limit_per_min: int = 12,
    extra_sections: dict[str, Any] | None = None,
) -> HubConfig:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    overrides: dict[str, Any] = {
        "db_path": tmp_path / "db" / "hub.sqlite3",
        "audit_ledger_path": tmp_path / "audit" / "ledger.jsonl",
        "plugins_dir": plugins_dir,
        "approval_timeout_s": approval_timeout_s,
        "media_stub_mode": "deterministic",
        "oauth_public_key": oauth_public_key,
        "oauth_shared_secret": oauth_shared_secret,
        "camera_authorized_nodes": camera_authorized_nodes,
        "max_volume_pct": max_volume_pct,
        "card_rate_limit_per_min": card_rate_limit_per_min,
    }
    if extra_sections is not None:
        overrides["extra_sections"] = extra_sections
    return load_config(env={}, overrides=overrides)


async def register_virtual_device(
    core: HubCore,
    node_id: str,
    *,
    display_name: str = "桌面小鸭测试机",
    model_id: str = "esp32s3-round-lcd",
    has_camera: bool = False,
    camera_authorized: bool = False,
    dnd_active: bool = False,
    sensors: tuple[str, ...] = ("temperature_c", "ambient_lux"),
    allowed_bots: tuple[str, ...] = (),
    active_bot_id: str | None = "grok-bot",
    screen_width: int = 240,
    screen_height: int = 240,
    screen_shape: str = "round",
    guide: str | None = "圆屏桌面终端，支持触控与拍照灯提示。",
    lan_ipv4: str | None = "192.168.50.88",
    network_ssid: str | None = "SecretOfficeWiFi",
) -> None:
    await core.register_device(
        DeviceRegistrationInput(
            node_id=node_id,
            protocol=DeviceProtocol.BBP_LITE,
            display_name=display_name,
            platform="esp32",
            device_family="esp32s3",
            model_id=model_id,
            firmware_version="1.0.0",
            active_bot_id=active_bot_id,
            allowed_bots=allowed_bots,
            allowed_bots_explicit=bool(allowed_bots),
            has_camera=has_camera,
            camera_authorized=camera_authorized,
            sensors=sensors,
            battery_pct=88,
            screen={
                "has_screen": screen_shape != "none",
                "shape": screen_shape,
                "width": screen_width,
                "height": screen_height,
                "touch": True,
            },
            guide=guide,
            lan_ipv4=lan_ipv4,
            lan_prefix=24 if lan_ipv4 else None,
            network_ssid=network_ssid,
        )
    )
    if dnd_active:
        core.registry.set_dnd(node_id, True)


@dataclass
class DeviceResponderScript:
    """控制虚拟设备对事件总线响应的可编程剧本。"""

    approval_decision: str | Callable[[dict[str, Any]], str | None] = "approve"
    approval_source: str = "touch_screen"
    approval_delay_s: float = 0.0
    selected_option_index: int | None = None
    offline_on_approval: bool = False
    camera_handler: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    sensor_handler: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    ignore_device_invoke: bool = False
    observed_events: list[HubEvent] = field(default_factory=list)


@contextlib.asynccontextmanager
async def run_virtual_device_responder(
    core: HubCore,
    *,
    node_id: str | None = None,
    script: DeviceResponderScript | None = None,
) -> AsyncIterator[DeviceResponderScript]:
    """订阅 HubCore 事件总线并模拟真实物理设备的同步/异步响应。"""
    active_script = script or DeviceResponderScript()
    sub = core.subscribe_events(node_id=node_id)

    async def _loop() -> None:
        while True:
            try:
                ev = await sub.get(timeout=0.5)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            active_script.observed_events.append(ev)
            ev_node = ev.node_id or ""
            payload = dict(ev.payload)

            if ev.event_type == "approval_prompt":
                if active_script.offline_on_approval:
                    core.registry.set_offline(ev_node, reason="simulated_disconnect")
                    continue

                if active_script.approval_delay_s > 0:
                    await asyncio.sleep(active_script.approval_delay_s)

                decision = (
                    active_script.approval_decision(payload)
                    if callable(active_script.approval_decision)
                    else active_script.approval_decision
                )
                if decision is None:
                    continue

                opt_idx = active_script.selected_option_index
                if opt_idx is None and decision == "approve" and payload.get("options"):
                    opt_idx = 0

                with contextlib.suppress(Exception):
                    await core.submit_approval_decision(
                        approval_id=str(payload["approval_id"]),
                        node_id=ev_node,
                        decision=decision,
                        interaction_id=str(payload["interaction_id"]),
                        nonce_token=str(payload["nonce_token"]),
                        source=active_script.approval_source,
                        origin_kind="options_widget" if payload.get("options") else None,
                        selected_option_index=opt_idx,
                    )

            elif ev.event_type == "device_invoke":
                if active_script.ignore_device_invoke:
                    continue
                invoke_id = str(payload.get("invoke_id", ""))
                command = str(payload.get("command", ""))
                if command == "camera.capture":
                    if active_script.camera_handler is not None:
                        custom = active_script.camera_handler(payload)
                        if custom is None:
                            continue
                        await core.submit_device_result(
                            node_id=ev_node,
                            invoke_id=invoke_id,
                            ok=True,
                            payload=custom,
                        )
                    else:
                        sample_jpeg = (
                            b"\xff\xd8\xff\xe0\x00\x10JFIF"
                            b"\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
                        )
                        await core.submit_device_result(
                            node_id=ev_node,
                            invoke_id=invoke_id,
                            ok=True,
                            payload={
                                "captured": True,
                                "mime_type": "image/jpeg",
                                "image_base64": base64.b64encode(sample_jpeg).decode("ascii"),
                                "byte_length": len(sample_jpeg),
                                "image_sha256": hashlib.sha256(sample_jpeg).hexdigest(),
                                "led_indicator_lit": True,
                            },
                        )
                elif command == "sensors.read":
                    if active_script.sensor_handler is not None:
                        custom = active_script.sensor_handler(payload)
                        if custom is None:
                            continue
                        await core.submit_device_result(
                            node_id=ev_node,
                            invoke_id=invoke_id,
                            ok=True,
                            payload=custom,
                        )
                    else:
                        await core.submit_device_result(
                            node_id=ev_node,
                            invoke_id=invoke_id,
                            ok=True,
                            payload={
                                "captured_at_ms": int(time.time() * 1000),
                                "readings": {
                                    "temperature_c": {"value": 24.6, "unit": "C", "status": "ok"},
                                    "ambient_lux": {"value": 310, "unit": "lux", "status": "ok"},
                                },
                            },
                        )

    task = asyncio.create_task(_loop())
    try:
        yield active_script
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sub.close()


@contextlib.asynccontextmanager
async def open_mcp_asgi_session(
    asgi_app: Any,
    bearer_token: str,
    *,
    base_url: str = "http://127.0.0.1",
    mcp_path: str = "/mcp",
) -> AsyncIterator[ClientSession]:
    """通过内存 ASGI 传输建立官方 mcp==2.3.0 Streamable HTTP 客户端会话。"""
    headers = {"Authorization": f"Bearer {bearer_token}"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=asgi_app),
        base_url=base_url,
        headers=headers,
        timeout=httpx2.Timeout(10.0, read=20.0),
        trust_env=False,
    ) as client:
        async with streamable_http_client(
            f"{base_url}{mcp_path}",
            http_client=client,
            terminate_on_close=True,
        ) as (read_stream, write_stream, *_):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


async def raw_post_mcp(
    asgi_app: Any,
    body: bytes | str | Mapping[str, Any],
    *,
    bearer_token: str | None = None,
    session_id: str | None = None,
    base_url: str = "http://127.0.0.1",
    mcp_path: str = "/mcp",
    accept: str = "application/json, text/event-stream",
    content_type: str = "application/json",
) -> httpx2.Response:
    """发送原始 HTTP POST 到 /mcp（禁用自动重定向），用于校验 401/403/404/400 状态码。"""
    headers: dict[str, str] = {
        "Accept": accept,
        "Content-Type": content_type,
    }
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id

    if isinstance(body, Mapping):
        raw_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    elif isinstance(body, str):
        raw_bytes = body.encode("utf-8")
    else:
        raw_bytes = body

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=asgi_app),
        base_url=base_url,
        follow_redirects=False,
        timeout=10.0,
        trust_env=False,
    ) as client:
        return await client.post(mcp_path, content=raw_bytes, headers=headers)
