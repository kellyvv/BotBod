"""深度审核 P1/P2 安全边界、鉴权、状态一致性与边缘桥接回归测试套件。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, QueryParams
from starlette.websockets import WebSocketDisconnect

from botbod_hub.app import (
    _resolve_oauth_public_key_material,
    create_app,
    install_redacting_log_filters,
)
from botbod_hub.config import ConfigError, HubConfig, load_config
from botbod_hub.console.auth import _MAX_FAILURE_ENTRIES, ConsoleAuthManager
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.core.edge_bridge import EdgeBridgeRegistry
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    AdapterCapabilities,
    AdapterManifest,
    AdapterMaturity,
    OutboundEvent,
    TurnModality,
    TurnRequest,
)
from botbod_hub.core.plugin_loader import PluginLoader
from botbod_hub.mcp_server import oauth_server as oauth_mod
from botbod_hub.mcp_server.auth import JwtTokenVerifier
from botbod_hub.mcp_server.events import (
    EventsSubscribeParams,
    McpEventManager,
    McpEventsConfig,
    WebhookDeliveryInput,
    _resolve_and_validate_public_ips,
    validate_webhook_url,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEST_WHSEC = "whsec_dGVzdC13ZWJob29rLXNlY3JldC0xMjM0NTY3ODkwMTI="
_TOK_A = "edge_reg_tok_a_" + "a" * 32
_TOK_B = "edge_reg_tok_b_" + "b" * 32


class _MinimalAdapter:
    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id
        self.sinks: list[Any] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: Any) -> dict[str, Any]:
        return {
            "accepted": True,
            "task_id": f"t-{turn_ctx.turn_id}",
            "status": "running",
            "accepted_at_ms": int(time.time() * 1000),
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        del decision
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self.sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        del session
        return {"stream_id": "s", "session_id": "s", "active": False}


def _manifest(bot_id: str, name: str, *, session_wake: bool = False) -> AdapterManifest:
    extra = {"session_wake": True} if session_wake else {}
    return AdapterManifest(
        id=bot_id,
        display_name=name,
        version="0.1.0",
        maturity=AdapterMaturity.COMPANION_SDK,
        compatible_hub=">=0.1.0,<0.2.0",
        capabilities=AdapterCapabilities(
            async_task=True,
            realtime_voice=False,
            outbound_mcp=False,
            approval_native=True,
            **extra,
        ),
    )


def _pkce() -> tuple[str, str]:
    verifier = "pkce-verifier-regression-0123456789abcdefghijklmnopqrstuvwxyz"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    return verifier, challenge


def _build_oauth_app(tmp_path: Path):
    cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit-ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(cfg, auto_bootstrap=True)
    return create_app(cfg, mount_mcp=True, mount_console=True)


def _complete_oauth_flow(
    client: TestClient,
    *,
    scope: str,
    redirect_uri: str = "https://chatgpt.com/connector_platform_oauth_redirect",
    client_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if client_id is None:
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "Regression Client",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201, reg.text
        client_id = reg.json()["client_id"]
    verifier, challenge = _pkce()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": "st-1",
        "scope": scope,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert m is not None
    resp = client.post(
        "/oauth/authorize",
        data={
            **params,
            "csrf_token": m.group(1),
            "decision": "approve",
            "bot_id": "openai-dots-mcp",
            "admin_password": "secret-admin-pass-123",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302, resp.text
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    return client_id, tok.json()


# ---------------------------------------------------------------------------
# P1-1 & P2-9: 权威绑定一致性与默认切换正则
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_voice_switch_does_not_overwrite_authoritative_binding(tmp_path: Path) -> None:
    cfg = load_config(
        env={"BOTBOD_AUTO_TTS_ON_BOT_REPLY": "false"},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty",
            "media_stub_mode": "deterministic",
        },
    )
    core = HubCore(cfg)
    core.router.register_adapter("bot-main", _MinimalAdapter("bot-main"), make_default=True)
    core.router.register_adapter("bot-sub", _MinimalAdapter("bot-sub"))
    await core.startup()
    try:
        reg_in = DeviceRegistrationInput(
            node_id="dev-auth-1",
            display_name="测试机",
            protocol=DeviceProtocol.BBP_LITE,
            platform="esp32s3",
            device_family="desktop_companion",
            model_id="botbod-waveshare-s3-175c",
            firmware_version="0.4.0",
            active_bot_id="bot-main",
        )
        await core.register_device(reg_in)
        core.router.set_authoritative_node_binding("dev-auth-1", "bot-main")

        # 语音切换仅改变当前会话活跃助手，不得覆写权威绑定
        res = core.router.switch_bot("dev-auth-1", "bot-sub", reason="voice_switch")
        assert res.ok is True
        assert core.router.get_active_bot("dev-auth-1") == "bot-sub"
        assert core.router.get_authoritative_node_binding("dev-auth-1") == "bot-main"

        # 硬件重连后统一收敛回控制台权威绑定，消除内存与磁盘分裂
        reconn = await core.register_device(reg_in.model_copy(update={"active_bot_id": "bot-sub"}))
        assert reconn.active_bot_id == "bot-main"
        assert core.router.get_active_bot("dev-auth-1") == "bot-main"

        # 控制台显式切换才会更新权威绑定
        res_console = core.router.switch_bot("dev-auth-1", "bot-sub", reason="console")
        assert res_console.ok is True
        assert core.router.get_authoritative_node_binding("dev-auth-1") == "bot-sub"

        # P2-9: 扩展切回默认正则
        for phrase in ("切回默认智能体", "请帮我恢复默认助手。", "return to default agent"):
            parsed = core.router.parse_voice_routing(phrase)
            assert parsed is not None and parsed.mode == "switch_default", phrase
    finally:
        await core.shutdown()


# ---------------------------------------------------------------------------
# P1-2 & P2-1: 出站域名强制白名单、DNS 重绑定防豁免、订阅幂等去重
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_2_allowed_hosts_enforced_and_dns_rebinding_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = frozenset({"chatgpt.com", "*.openai.com"})
    assert (
        validate_webhook_url("https://connectors.api.openai.com/cb", allowed_hosts=allowed)
        == "https://connectors.api.openai.com/cb"
    )
    # 非白名单公网 HTTPS 域名必须被强制拒绝
    with pytest.raises(ValueError, match="白名单"):
        validate_webhook_url("https://evil.example.com/hook", allowed_hosts=allowed)

    # 公网通配符白名单命中时仍不得豁免 DNS 重绑定检查
    async def _fake_getaddrinfo(self: Any, host: str, port: int, **kwargs: Any) -> list[Any]:
        del self, host, kwargs
        return [(2, 1, 6, "", ("127.0.0.1", port))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo.__get__(loop, type(loop)))
    with pytest.raises(ValueError, match="重绑定|私网|环回"):
        await _resolve_and_validate_public_ips(
            "connectors.api.openai.com",
            443,
            allow_private_urls=False,
            allowed_hosts=allowed,
        )


@pytest.mark.asyncio
async def test_p1_2_restricted_empty_allowed_bots_and_p2_1_idempotent_subscribe(
    tmp_path: Path,
) -> None:
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty",
            "media_stub_mode": "deterministic",
        }
    )
    core = HubCore(cfg)
    await core.startup()
    delivered: list[dict[str, Any]] = []
    persist_path = tmp_path / "subs.json"
    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(
            max_subscriptions_per_principal=1,
            retry_base_delay_s=0.01,
        ),
        http_transport=httpx.MockTransport(
            lambda req: (delivered.append(json.loads(req.content)), httpx.Response(200))[1]
        ),
        persistence_path=persist_path,
    )
    try:
        await core.register_device(
            DeviceRegistrationInput(
                node_id="dev-sub-1",
                display_name="机1",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="m",
                firmware_version="0.4.0",
                active_bot_id="dots",
                allowed_bots=(),
                allowed_bots_explicit=True,
            )
        )
        core.registry.set_allowed_bots("dev-sub-1", [], restricted=True)
        # allowed_bots_restricted=True 且空列表时必须拒绝订阅
        assert ev_mgr._is_bot_authorized_for_node("dev-sub-1", "grok-bot") is False

        core.registry.set_allowed_bots("dev-sub-1", ["dots"], restricted=True)
        assert ev_mgr._is_bot_authorized_for_node("dev-sub-1", "grok-bot") is False
        assert ev_mgr._is_bot_authorized_for_node("dev-sub-1", "dots") is True

        from mcp.server.auth.provider import AccessToken

        tok = AccessToken(
            token="opaque-test-token",
            client_id="dots",
            scopes=["physical:read"],
            expires_at=int(time.time()) + 3600,
            subject="bot:dots",
            claims={"bot_id": "dots", "sub": "bot:dots"},
        )
        params = EventsSubscribeParams(
            name="hardware.voice_message",
            arguments={"node_id": "dev-sub-1"},
            delivery=WebhookDeliveryInput(
                mode="webhook",
                url="https://connectors.api.openai.com/hook/abc",
                secret=_TEST_WHSEC,
            ),
        )
        r1 = await ev_mgr.subscribe(params, access_token=tok)
        # 配额为 1 时，不带 subscriptionId 重复订阅同键必须幂等替换而非触发配额错误或双投
        r2 = await ev_mgr.subscribe(params, access_token=tok)
        assert ev_mgr.subscription_count == 1
        assert r2["subscriptionId"] != r1["subscriptionId"]

        ev_mgr._publish_mcp_event(
            name="hardware.voice_message",
            node_id="dev-sub-1",
            bot_id="dots",
            data={"text": "hello"},
        )
        await asyncio.sleep(0.1)
        assert len(delivered) == 1

        # 构造含重复同键历史订阅的持久化文件，冷启动加载后自动收敛为到期最晚的 1 条
        raw_saved = json.loads(persist_path.read_text(encoding="utf-8"))
        dup_entry = dict(raw_saved["subscriptions"][0])
        dup_entry["subscription_id"] = "sub_older_dup"
        dup_entry["expires_at_ms"] -= 60_000
        raw_saved["subscriptions"].append(dup_entry)
        persist_path.write_text(json.dumps(raw_saved), encoding="utf-8")

        ev_mgr2 = McpEventManager(core, persistence_path=persist_path)
        assert ev_mgr2.subscription_count == 1
        assert r2["subscriptionId"] in ev_mgr2._subscriptions
        await ev_mgr2.aclose()
    finally:
        await ev_mgr.aclose()
        await core.shutdown()


# ---------------------------------------------------------------------------
# P1-4 & httpx 日志降级: 公钥路径缺失 fail-closed
# ---------------------------------------------------------------------------


def test_p1_4_missing_oauth_public_key_path_fails_closed(tmp_path: Path) -> None:
    missing = str(tmp_path / "oauth_public.pem")
    with pytest.raises(ConfigError, match="不存在"):
        _resolve_oauth_public_key_material(missing)

    with pytest.raises(ConfigError, match="不存在"):
        _resolve_oauth_public_key_material("relative_key.pub")

    with pytest.raises(ValueError, match="拒绝"):
        JwtTokenVerifier(public_key=missing)

    install_redacting_log_filters()
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    # 确保不存在能用路径字符串签出的 HS256 令牌通过空 verifier
    forged = jwt.encode(
        {"sub": "attacker", "exp": int(time.time()) + 3600},
        missing,
        algorithm="HS256",
    )
    verifier = JwtTokenVerifier()
    assert asyncio.run(verifier.verify_token(forged)) is None


# ---------------------------------------------------------------------------
# P1-3 & P1-8: OAuth 摘要落盘、scope 收敛、限流、禁止驱逐活跃客户端与 CSRF
# ---------------------------------------------------------------------------


def test_p1_8_oauth_hashed_storage_migration_scope_and_revoked_refresh(tmp_path: Path) -> None:
    app = _build_oauth_app(tmp_path)
    state_file = tmp_path / "secrets" / "mcp_oauth_state.json"
    with TestClient(app) as client:
        init_r = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "SecHub",
                "admin_password": "secret-admin-pass-123",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        assert init_r.status_code == 200

        client_id, tok_data = _complete_oauth_flow(client, scope="physical:read")
        access_tok = tok_data["access_token"]
        refresh_tok = tok_data["refresh_token"]
        assert tok_data["scope"] == "physical:read"

        # 磁盘绝不可包含明文 access_token，仅保存 SHA-256 摘要键与缩小后的 scope
        raw_disk = state_file.read_text(encoding="utf-8")
        assert access_tok not in raw_disk
        assert refresh_tok not in raw_disk
        parsed = json.loads(raw_disk)
        digest = hashlib.sha256(access_tok.encode("utf-8")).hexdigest()
        assert digest in parsed["tokens"]
        assert parsed["tokens"][digest]["scope"] == "physical:read"

        # 验证缩小后的 scope 在验签器中生效（绝不静默放大）
        oauth_srv = app.state.mcp_oauth_server
        verified = asyncio.run(oauth_srv._verifier.verify_token(access_tok))
        assert verified is not None
        assert verified.scopes == ["physical:read"]

        # 请求完全未知的 scope 必须返回 invalid_scope
        _, challenge = _pkce()
        bad_scope = client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "state": "s",
                "scope": "totally:unknown",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert bad_scope.status_code == 302
        assert "error=invalid_scope" in bad_scope.headers["location"]

    # 模拟旧格式明文键落盘，重启后应自动迁移为 SHA-256 摘要键并仍可用
    legacy_tok = "bbdt_oauth_legacy_plain_token_0123456789"
    parsed_legacy = json.loads(state_file.read_text(encoding="utf-8"))
    parsed_legacy["tokens"][legacy_tok] = {
        "client_id": client_id,
        "bot_id": "openai-dots-mcp",
        "scope": "physical:read",
        "issued_at": int(time.time()),
        "expires_at": int(time.time()) + 3600,
        "refresh_expires_at": int(time.time()) + 7200,
        "refresh_token_hash": hashlib.sha256(b"legacy-rt").hexdigest(),
    }
    # 将第一条模拟为已吊销 access_token 但保留 refresh_token（用于审计卫生轮转）
    rec0 = parsed_legacy["tokens"].pop(digest)
    rec0["expires_at"] = 0
    rec0["access_token_revoked"] = True
    parsed_legacy["tokens"]["revoked_sentinel_001"] = rec0
    state_file.write_text(json.dumps(parsed_legacy), encoding="utf-8")

    app2 = _build_oauth_app(tmp_path)
    with TestClient(app2) as client2:
        # 旧明文键已从磁盘清除并迁移为摘要
        migrated_disk = state_file.read_text(encoding="utf-8")
        assert legacy_tok not in migrated_disk
        verifier2 = app2.state.mcp_oauth_server._verifier
        assert asyncio.run(verifier2.verify_token(legacy_tok)) is not None
        # 被吊销的旧 access_token 必须失效
        assert asyncio.run(verifier2.verify_token(access_tok)) is None
        # 保留的 refresh_token 仍可正常换取新令牌并保持缩小后的 scope
        ref_r = client2.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_tok,
            },
        )
        assert ref_r.status_code == 200, ref_r.text
        assert ref_r.json()["scope"] == "physical:read"
        assert ref_r.json()["access_token"] != access_tok


def test_p1_3_oauth_dcr_protects_active_clients_rate_limits_and_csrf(tmp_path: Path) -> None:
    app = _build_oauth_app(tmp_path)
    with TestClient(app) as client:
        client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "SecHub2",
                "admin_password": "secret-admin-pass-123",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        oauth_srv = app.state.mcp_oauth_server
        # 先注册并授权 1 个合法客户端
        legit_id, _ = _complete_oauth_flow(client, scope="physical:read")

        # 内部直接绕过 IP 限流灌入远超 256 个未授权客户端，合法客户端绝不可被驱逐
        for i in range(oauth_mod._MAX_REGISTERED_CLIENTS + 20):
            code, _ = oauth_srv.register_client(
                {
                    "client_name": f"spam-{i}",
                    "redirect_uris": [f"https://spam-{i}.example.com/cb"],
                }
            )
            assert code == 201
        assert oauth_srv.get_client(legit_id) is not None

        # 单 IP 经 HTTP 路由注册超过 10 次必须返回 429 并带 Retry-After
        got_429 = False
        for i in range(15):
            r = client.post(
                "/oauth/register",
                json={"client_name": f"rl-{i}", "redirect_uris": ["https://a.example.com/cb"]},
            )
            if r.status_code == 429:
                assert "retry-after" in r.headers
                got_429 = True
                break
        assert got_429

        # 管理员签发 CSRF 后，不同 IP 灌满 512 个 CSRF 绝不可驱逐管理员令牌
        admin_csrf = oauth_srv.issue_csrf(client_ip="198.51.100.1")
        assert admin_csrf is not None
        for i in range(oauth_mod._MAX_PENDING_CSRF + 50):
            oauth_srv.issue_csrf(client_ip=f"203.0.113.{i % 250}")
        assert oauth_srv.consume_csrf(admin_csrf) is True

        # 当全部 256 槽位均持有活跃令牌时，新注册返回 429 拒绝驱逐
        now = int(time.time())
        with oauth_srv._lock:
            oauth_srv._clients.clear()
            oauth_srv._tokens.clear()
            for i in range(oauth_mod._MAX_REGISTERED_CLIENTS):
                cid = f"active_{i}"
                oauth_srv._clients[cid] = {
                    "client_id": cid,
                    "redirect_uris": ["https://ok.example.com/cb"],
                    "token_endpoint_auth_method": "none",
                }
                oauth_srv._tokens[hashlib.sha256(cid.encode()).hexdigest()] = {
                    "client_id": cid,
                    "expires_at": now + 3600,
                    "refresh_expires_at": now + 7200,
                }
        full_code, full_body = oauth_srv.register_client(
            {"client_name": "overflow", "redirect_uris": ["https://x.example.com/cb"]}
        )
        assert full_code == 429
        assert full_body["error"] == "too_many_clients"


# ---------------------------------------------------------------------------
# P1-9: PluginLoader fail_fast 透传
# ---------------------------------------------------------------------------


def test_p1_9_plugin_loader_fail_fast_propagates(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": _REPO_ROOT / "adapters",
            "extra_sections": {
                "adapters": {
                    "skydive-mac": {"api_key": "forbidden-secret-val"},
                }
            },
        }
    )
    res_ff = PluginLoader(cfg, fail_fast=True).discover_and_load(enabled_bots=["skydive-mac"])
    assert "skydive-mac" not in res_ff.loaded
    assert any(s.bot_id == "skydive-mac" for s in res_ff.skipped)


# ---------------------------------------------------------------------------
# P1-10 & P2-6 & P2-8: EdgeBridgeRegistry 竞态、代次、属主与跨线程关闭
# ---------------------------------------------------------------------------


class _RaceWs:
    def __init__(self, token: str, *, on_accept: Any = None) -> None:
        self.headers = Headers(
            {"authorization": f"Bearer {token}", "x-botbod-edge-id": "race-node"}
        )
        self.query_params = QueryParams("")
        self.client = SimpleNamespace(host="198.51.100.9", port=1234)
        self._on_accept = on_accept
        self.closed: list[tuple[int, str]] = []
        self._q: asyncio.Queue[str | None] = asyncio.Queue()

    async def accept(self, subprotocol: str | None = None) -> None:
        del subprotocol
        if self._on_accept is not None:
            self._on_accept()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))
        await self._q.put(None)

    async def receive_text(self) -> str:
        item = await self._q.get()
        if item is None:
            raise WebSocketDisconnect(code=self.closed[-1][0] if self.closed else 1006)
        return item


@pytest.mark.asyncio
async def test_p1_10_edge_bridge_races_generation_owner_and_cross_thread() -> None:
    reg = EdgeBridgeRegistry()
    events: list[tuple[str, bool, dict[str, Any]]] = []

    async def _noop(_raw: str) -> None:
        return None

    async def _cb_old(conn: bool, info: dict[str, Any]) -> None:
        events.append(("old", conn, info))

    async def _cb_new(conn: bool, info: dict[str, Any]) -> None:
        events.append(("new", conn, info))

    owner_1 = object()
    owner_2 = object()
    reg.register_channel(
        "bot-edge", token=_TOK_A, on_message=_noop, on_state_change=_cb_old, owner=owner_1
    )

    # 1. accept() 期间令牌轮转 -> 二次核验拒绝绑定并返回 4003
    ws_stale = _RaceWs(
        _TOK_A,
        on_accept=lambda: reg.register_channel(
            "bot-edge", token=_TOK_B, on_message=_noop, on_state_change=_cb_new, owner=owner_2
        ),
    )
    await reg.handle_websocket("bot-edge", ws_stale)  # type: ignore[arg-type]
    assert ws_stale.closed and ws_stale.closed[0][0] == 4003
    assert reg.is_connected("bot-edge") is False

    # 2. 旧 owner 调用 unregister_channel 不得误注销新 owner 槽位
    await reg.unregister_channel("bot-edge", owner=owner_1)
    assert reg.is_registered("bot-edge") is True

    # 3. 跨线程令牌轮转应通过 call_soon_threadsafe 关闭旧连接并通知 on_state_change(False)
    events.clear()
    ws_live = _RaceWs(_TOK_B)
    task = asyncio.create_task(reg.handle_websocket("bot-edge", ws_live))  # type: ignore[arg-type]
    for _ in range(30):
        if reg.is_connected("bot-edge"):
            break
        await asyncio.sleep(0.01)
    assert reg.is_connected("bot-edge") is True

    def _rotate_in_thread() -> None:
        reg.register_channel(
            "bot-edge", token=_TOK_A, on_message=_noop, on_state_change=_cb_new, owner=owner_2
        )

    t = threading.Thread(target=_rotate_in_thread)
    t.start()
    t.join()
    await asyncio.wait_for(task, timeout=2.0)
    await asyncio.sleep(0.05)
    assert any(code == 4003 for code, _ in ws_live.closed)
    assert any(tag == "new" and conn is False for tag, conn, _ in events)

    # 4. 单活替换：旧连接收到 False 且新连接收到 True，旧连接 finally 不会晚于新连接发 False
    events.clear()
    ws1 = _RaceWs(_TOK_A)
    t1 = asyncio.create_task(reg.handle_websocket("bot-edge", ws1))  # type: ignore[arg-type]
    for _ in range(30):
        if reg.is_connected("bot-edge"):
            break
        await asyncio.sleep(0.01)
    ws2 = _RaceWs(_TOK_A)
    t2 = asyncio.create_task(reg.handle_websocket("bot-edge", ws2))  # type: ignore[arg-type]
    await asyncio.wait_for(t1, timeout=2.0)
    await asyncio.sleep(0.05)
    assert any(code == 4001 for code, _ in ws1.closed)
    assert events[-1][1] is True
    assert reg.is_connected("bot-edge") is True

    # 5. rotate_close_if_token_changed 发 4003
    assert reg.rotate_close_if_token_changed("bot-edge", _TOK_B) is True
    await asyncio.wait_for(t2, timeout=2.0)
    assert any(code == 4003 for code, _ in ws2.closed)


# ---------------------------------------------------------------------------
# P2-3 & P2-7: 离线边缘切换预检、task_error 回滚与 _failures 有界清理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_3_offline_edge_precheck_and_error_rollback(tmp_path: Path) -> None:
    cfg = load_config(
        env={"BOTBOD_AUTO_TTS_ON_BOT_REPLY": "false"},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty",
            "media_stub_mode": "deterministic",
        },
    )
    core = HubCore(cfg)
    core.router.register_adapter(
        "bot-main",
        _MinimalAdapter("bot-main"),
        manifest=_manifest("bot-main", "主助手"),
        make_default=True,
    )
    edge_adapter = _MinimalAdapter("bot-edge")
    core.router.register_adapter(
        "bot-edge", edge_adapter, manifest=_manifest("bot-edge", "远端助手", session_wake=True)
    )
    core.router.set_voice_aliases({"bot-edge": ["远端"]})
    await core.startup()
    try:
        await core.register_device(
            DeviceRegistrationInput(
                node_id="dev-p23",
                display_name="机",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="m",
                firmware_version="0.4.0",
                active_bot_id="bot-main",
            )
        )

        async def _noop(_raw: str) -> None:
            return None

        core.edge_bridge.register_channel("bot-edge", token=_TOK_A, on_message=_noop)
        # 边缘通道已注册但离线：语音切换应拒绝切入、保持原助手且不将原助手卡死在 LISTENING
        from botbod_hub.core.state_machine import TerminalState

        core.state_machine.transition(
            "dev-p23", "bot-main", TerminalState.LISTENING, reason="ptt", turn_id="t-off"
        )
        ack = await core.submit_turn(
            TurnRequest(
                turn_id="t-off", node_id="dev-p23", modality=TurnModality.TEXT, text="打开远端"
            )
        )
        assert ack.accepted is True
        assert core.router.get_active_bot("dev-p23") == "bot-main"
        assert core.state_machine.get_state("dev-p23", "bot-main") != TerminalState.LISTENING

        # 显式 switch_bot 切走后应清空旧语音切换记录，避免后续误回滚
        core._last_voice_switch_prev["dev-p23"] = ("bot-edge", "bot-main")
        await core.switch_bot("dev-p23", "bot-edge", reason="console")
        assert "dev-p23" not in core._last_voice_switch_prev
        await core.switch_bot("dev-p23", "bot-main", reason="console")

        # 模拟语音切换成功后遭遇 edge_offline task_error -> 自动回滚回 bot-main
        core.router.switch_bot("dev-p23", "bot-edge", reason="voice_switch")
        core._last_voice_switch_prev["dev-p23"] = ("bot-edge", "bot-main")
        from botbod_hub.core.models import AdapterError, AdapterErrorCode

        await core._on_adapter_outbound_event(
            OutboundEvent.task_error(
                bot_id="bot-edge",
                session_id="s1",
                node_id="dev-p23",
                task_id="t-err",
                error=AdapterError(AdapterErrorCode.BRIDGE_DISCONNECTED, "edge_offline"),
            )
        )
        assert core.router.get_active_bot("dev-p23") == "bot-main"
    finally:
        await core.shutdown()


def test_p2_7_console_auth_failures_bounded() -> None:
    mgr = ConsoleAuthManager()
    for i in range(_MAX_FAILURE_ENTRIES + 200):
        mgr.record_login_failure(f"198.51.{i // 256}.{i % 256}")
    assert len(mgr._failures) <= _MAX_FAILURE_ENTRIES


def test_p2_7_check_rate_limit_does_not_evict_locked_ip() -> None:
    from botbod_hub.console.auth import ConsoleAuthError

    mgr = ConsoleAuthManager()
    for _ in range(5):
        mgr.record_login_failure("10.0.0.1")
    for i in range(_MAX_FAILURE_ENTRIES + 50):
        mgr.record_login_failure(f"10.1.{i // 256}.{i % 256}")
    # 只读查询与大量单次失败 IP 均不得挤出处于锁定态的攻击源
    assert len(mgr._failures) == _MAX_FAILURE_ENTRIES
    with pytest.raises(ConsoleAuthError):
        mgr.check_rate_limit("10.0.0.1")


@pytest.mark.asyncio
async def test_p1_4_and_p1_8_follow_up_regressions(tmp_path: Path) -> None:
    import hashlib
    import json
    import time
    from types import SimpleNamespace

    from botbod_hub.app import _resolve_oauth_public_key_material
    from botbod_hub.config import ConfigError
    from botbod_hub.mcp_server.auth import JwtTokenVerifier
    from botbod_hub.mcp_server.oauth_server import McpOAuthServer

    # 1. 非 PEM 内容的公钥文件必须故障闭锁，不得退化为 HS256 对称密钥
    bad_pem = tmp_path / "oauth_public.pem"
    bad_pem.write_text("placeholder-not-a-pem", encoding="utf-8")
    with pytest.raises(ConfigError):
        _resolve_oauth_public_key_material(str(bad_pem))

    # 2. 64 位小写十六进制明文令牌（如 openssl rand -hex 32）不得被误判为 SHA-256 摘要
    hex_tok = "a" * 64
    now = int(time.time())
    verifier = JwtTokenVerifier(
        opaque_tokens={
            hex_tok: {
                "bot_id": "b1",
                "sub": "bot:b1",
                "scope": "mcp:tools",
                "exp": now + 3600,
            }
        }
    )
    verified = await verifier._verify_opaque(hex_tok)
    assert verified is not None and verified.client_id == "b1"

    # 3. refresh_token 遇到错误 client_id 不得销毁合法刷新令牌，且无效历史 scope 不得提权回全量
    rt_stub = SimpleNamespace(core=SimpleNamespace(ledger=None, router=None), console_handle=None)
    rt_ok = "bbrt_followup_ok_1234567890"
    rt_empty_scope = "bbrt_followup_empty_1234567890"
    state_path = tmp_path / "oauth_state.json"
    state_path.write_text(
        json.dumps(
            {
                "clients": {
                    "c1": {
                        "client_id": "c1",
                        "token_endpoint_auth_method": "none",
                        "redirect_uris": ["https://example.com/cb"],
                        "client_name": "c1",
                    },
                    "c2": {
                        "client_id": "c2",
                        "token_endpoint_auth_method": "none",
                        "redirect_uris": ["https://example.com/cb"],
                        "client_name": "c2",
                    },
                },
                "tokens": {
                    "revoked_111111111111111111111111": {
                        "client_id": "c1",
                        "bot_id": "b1",
                        "scope": "mcp:tools",
                        "issued_at": now - 10,
                        "expires_at": 0,
                        "refresh_expires_at": now + 3600,
                        "refresh_token_hash": hashlib.sha256(rt_ok.encode("utf-8")).hexdigest(),
                        "access_token_revoked": True,
                    },
                    "revoked_222222222222222222222222": {
                        "client_id": "c1",
                        "bot_id": "b1",
                        "scope": "unknown:only",
                        "issued_at": now - 10,
                        "expires_at": 0,
                        "refresh_expires_at": now + 3600,
                        "refresh_token_hash": hashlib.sha256(
                            rt_empty_scope.encode("utf-8")
                        ).hexdigest(),
                        "access_token_revoked": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    srv = McpOAuthServer(runtime=rt_stub, token_verifier=verifier, state_path=state_path)
    bad_code, _ = srv.exchange_token(
        grant_type="refresh_token", client_id="c2", client_secret="", refresh_token=rt_ok
    )
    assert bad_code == 400
    ok_code, ok_body = srv.exchange_token(
        grant_type="refresh_token", client_id="c1", client_secret="", refresh_token=rt_ok
    )
    assert ok_code == 200 and ok_body["scope"] == "mcp:tools"

    esc_code, esc_body = srv.exchange_token(
        grant_type="refresh_token", client_id="c1", client_secret="", refresh_token=rt_empty_scope
    )
    assert esc_code == 400 and esc_body["error"] == "invalid_scope"


@pytest.mark.asyncio
async def test_p1_10_edge_bridge_rotation_preserves_old_loop_and_clears_owner() -> None:
    import asyncio
    import threading

    from botbod_hub.core.edge_bridge import EdgeBridgeRegistry

    eb = EdgeBridgeRegistry()
    loop_a = asyncio.new_event_loop()
    loop_b = asyncio.new_event_loop()
    try:
        owner_old = object()

        async def _noop(_raw: str) -> None:
            return None

        eb.register_channel("bot-loop", token=_TOK_A, on_message=_noop, owner=owner_old)
        eb._slots["bot-loop"].loop = loop_a

        class _FakeWs:
            async def close(self, code: int = 1000, reason: str = "") -> None:
                _ = (code, reason)

        eb._slots["bot-loop"].websocket = _FakeWs()  # type: ignore[assignment]
        seen_loops: list[object] = []

        def _spy_close(ws: object, *, code: int, reason: str, loop: object = None) -> None:
            _ = (ws, code, reason)
            seen_loops.append(loop)

        eb._schedule_close = _spy_close  # type: ignore[method-assign]

        async def _rotate_in_b() -> None:
            eb.register_channel("bot-loop", token=_TOK_B, on_message=_noop)

        th = threading.Thread(target=lambda: loop_b.run_until_complete(_rotate_in_b()))
        th.start()
        th.join(timeout=5)
        assert seen_loops == [loop_a]
        assert eb._slots["bot-loop"].owner is None
        # 旧属主尝试注销已易主（无属主）槽位时不得误删
        await eb.unregister_channel("bot-loop", owner=owner_old)
        assert eb.is_registered("bot-loop")
    finally:
        loop_a.close()
        loop_b.close()


@pytest.mark.asyncio
async def test_p2_1_cold_start_dedup_before_quota_truncation(tmp_path: Path) -> None:
    import base64
    import json
    import time

    from botbod_hub.config import HubConfig
    from botbod_hub.core.hub_core import HubCore
    from botbod_hub.mcp_server.events import McpEventManager, McpEventsConfig

    core = HubCore(HubConfig(db_path=":memory:"))
    try:
        subs_path = tmp_path / "subs.json"
        now_ms = int(time.time() * 1000)
        sec = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
        items = [
            {
                "subscription_id": f"sub_{i}",
                "event_name": "hardware.voice_message",
                "arguments": {},
                "url": "https://chatgpt.com/hook",
                "secret": sec,
                "principal_key": "p1",
                "bot_id": "b1",
                "created_at_ms": now_ms + i,
                "expires_at_ms": now_ms + (i + 1) * 100_000,
                "refresh_before_ms": now_ms + (i + 1) * 90_000,
            }
            for i in range(4)
        ]
        subs_path.write_text(json.dumps({"schema_version": 1, "subscriptions": items}), "utf-8")
        cfg = McpEventsConfig(
            max_subscriptions_per_principal=2,
            max_total_subscriptions=2,
            allowed_webhook_hosts=frozenset({"chatgpt.com"}),
        )
        mgr = McpEventManager(core, config=cfg, persistence_path=subs_path)
        assert list(mgr._subscriptions.keys()) == ["sub_3"]
    finally:
        await core.shutdown()
