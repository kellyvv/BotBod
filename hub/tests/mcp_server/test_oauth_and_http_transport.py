"""BotBod M2-5 OAuth 2.1 鉴权、401/400/404/403 状态码拦截链与 HTTP 传输集成测试。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import socket
import warnings
from pathlib import Path
from typing import Any

import httpx2
import jwt
import uvicorn
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp_test_helpers import (
    ALL_PHYSICAL_SCOPES,
    TokenMintFactory,
    build_isolated_config,
    open_mcp_asgi_session,
    raw_post_mcp,
    register_virtual_device,
)

from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server import (
    JwtTokenVerifier,
    create_mcp_app,
    create_mcp_asgi_app,
    load_mcp_contracts,
    mount_mcp_to_fastapi,
)


def _initialize_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "mcp-unit-probe", "version": "1.0.0"},
        },
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_tools_list_exact_alignment_and_no_deprecation_warning(tmp_path: Path) -> None:
    """TC-F16-L1-01：真实 ClientSession 与 tools.json 逐字段一致且零弃用告警。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mcp_app = create_mcp_app(core)
        deprecation_msgs = [
            str(w.message) for w in caught if "validate_token_resource" in str(w.message)
        ]
        assert deprecation_msgs == [], f"不应触发 AuthSettings 弃用告警: {deprecation_msgs}"

        contracts = load_mcp_contracts()
        async with mcp_app.router.lifespan_context(mcp_app):
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                listed = await sess.list_tools()

        assert len(listed.tools) == 6
        listed_map = {tool.name: tool for tool in listed.tools}
        assert set(listed_map.keys()) == set(contracts.tools.keys())

        for name, spec in contracts.tools.items():
            tool = listed_map[name]
            dumped = tool.model_dump(by_alias=True, exclude_none=True)
            assert dumped["title"] == spec.title
            assert dumped["description"] == spec.description
            assert dumped["inputSchema"] == spec.input_schema
            assert dumped["outputSchema"] == spec.output_schema
            assert dumped["annotations"] == spec.annotations
    finally:
        await core.shutdown()


async def test_oauth_401_matrix_and_no_421_on_portless_host(tmp_path: Path) -> None:
    """TC-F16-L2-01/02/08：缺头、格式错、篡改、过期、alg=none、错误 iss/aud 与无端口 Host 校验。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        extra_sections={
            "mcp": {
                "issuer": factory.issuer,
                "audience": factory.audience,
            }
        },
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        mcp_app = create_mcp_app(core)
        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 缺失 Authorization 头 -> 401
            r_missing = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=None)
            assert r_missing.status_code == 401
            assert "www-authenticate" in r_missing.headers

            # 2. 篡改 JWT 签名 -> 401
            r_forged = await raw_post_mcp(
                mcp_app,
                _initialize_payload(),
                bearer_token=factory.mint_forged_token(),
            )
            assert r_forged.status_code == 401
            assert "www-authenticate" in r_forged.headers

            # 3. 已过期 JWT -> 401
            r_expired = await raw_post_mcp(
                mcp_app,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "botbod_ask_approval", "arguments": {}},
                },
                bearer_token=factory.mint_expired_token(),
            )
            assert r_expired.status_code == 401
            assert "www-authenticate" in r_expired.headers

            # 4. 伪造 alg=none 无签名 JWT -> 401
            none_tok = jwt.encode(
                {"sub": "attacker", "scopes": list(ALL_PHYSICAL_SCOPES), "exp": 9999999999},
                key="",
                algorithm="none",
            )
            r_none = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=none_tok)
            assert r_none.status_code == 401

            # 5. issuer / audience 不匹配 -> 401
            bad_iss = factory.mint_token(issuer="https://evil.invalid")
            r_iss = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=bad_iss)
            assert r_iss.status_code == 401
            bad_aud = factory.mint_token(audience="wrong-audience")
            r_aud = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=bad_aud)
            assert r_aud.status_code == 401

            # 6. 合法令牌发往无端口 http://127.0.0.1/mcp -> 200（绝不触发 421）
            r_ok = await raw_post_mcp(
                mcp_app,
                _initialize_payload(),
                bearer_token=factory.mint_token(),
                base_url="http://127.0.0.1",
            )
            assert r_ok.status_code == 200
            assert "mcp-session-id" in r_ok.headers
    finally:
        await core.shutdown()


async def test_asymmetric_rs256_eddsa_opaque_and_key_confusion_blocked(tmp_path: Path) -> None:
    """验证 RS256/EdDSA PEM 公钥、不透明令牌自省及防止 PEM 公钥被用作 HS256 对称密钥的混淆攻击。"""
    rsa_factory = TokenMintFactory(algorithm="RS256")
    ed_factory = TokenMintFactory(algorithm="EdDSA")

    # 1. RS256 + 不透明令牌 + 防公钥混淆
    cfg_rsa = build_isolated_config(
        tmp_path / "rsa",
        oauth_public_key=rsa_factory.verification_key,
        extra_sections={
            "mcp": {
                "opaque_tokens": {
                    "opaque-ro-token-01": {
                        "client_id": "grok-bot",
                        "bot_id": "grok-bot",
                        "scopes": ["physical:read"],
                        "exp": 9999999999,
                    }
                }
            }
        },
    )
    core_rsa = HubCore(cfg_rsa)
    await core_rsa.startup()
    try:
        app_rsa = create_mcp_app(core_rsa)
        async with app_rsa.router.lifespan_context(app_rsa):
            async with open_mcp_asgi_session(app_rsa, rsa_factory.mint_token()) as sess:
                res = await sess.call_tool("botbod_list_devices", {})
                assert res.is_error is False

            # 不透明只读令牌握手成功，但调用 botbod_speak 应返 403
            r_init = await raw_post_mcp(
                app_rsa,
                _initialize_payload(),
                bearer_token="opaque-ro-token-01",
            )
            assert r_init.status_code == 200
            r_forbidden = await raw_post_mcp(
                app_rsa,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "botbod_speak", "arguments": {"text": "hi"}},
                },
                bearer_token="opaque-ro-token-01",
                session_id=r_init.headers.get("mcp-session-id"),
            )
            assert r_forbidden.status_code == 403

            # 公钥混淆攻击：手工构造以 PEM 公钥文本做 HS256 签名的 JWT，必须返回 401
            def _b64url(data: bytes) -> str:
                return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

            hdr_b64 = _b64url(b'{"alg":"HS256","typ":"JWT"}')
            pl_b64 = _b64url(
                json.dumps(
                    {
                        "sub": "attacker",
                        "scopes": list(ALL_PHYSICAL_SCOPES),
                        "exp": 9999999999,
                    }
                ).encode("utf-8")
            )
            signing_input = f"{hdr_b64}.{pl_b64}".encode("ascii")
            sig_b64 = _b64url(
                hmac.new(
                    rsa_factory.verification_key.encode("utf-8"),
                    signing_input,
                    hashlib.sha256,
                ).digest()
            )
            confused_tok = f"{hdr_b64}.{pl_b64}.{sig_b64}"
            r_confused = await raw_post_mcp(
                app_rsa, _initialize_payload(), bearer_token=confused_tok
            )
            assert r_confused.status_code == 401
    finally:
        await core_rsa.shutdown()

    # 2. EdDSA PEM 公钥验签
    verifier_ed = JwtTokenVerifier(public_key=ed_factory.verification_key)
    verified = await verifier_ed.verify_token(ed_factory.mint_token())
    assert verified is not None
    assert "physical:approve" in verified.scopes


async def test_400_parse_error_and_404_session_not_found(tmp_path: Path) -> None:
    """TC-F16-L2-05/07：损坏 JSON 返回 HTTP 400(-32700)，未知或跨主体 Mcp-Session-Id 返回 404。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        mcp_app = create_mcp_app(core)
        tok_a = factory.mint_token(subject="user-a", bot_id="grok-bot")
        tok_b = factory.mint_token(subject="user-b", bot_id="openai-dots")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 截断 JSON，即使带普通 Accept 头也必须优先返回 400 与 -32700 且不新建会话
            r_bad = await raw_post_mcp(
                mcp_app,
                b'{"jsonrpc":"2.0","id":1,"method":',
                bearer_token=tok_a,
                accept="text/plain",
            )
            assert r_bad.status_code == 400
            err_body = r_bad.json()
            assert err_body["error"]["code"] == -32700
            assert len(mcp_app.session_manager._server_instances) == 0

            # 2. 非法 UTF-8 字节 -> 400 / -32700
            r_utf8 = await raw_post_mcp(mcp_app, b"\xff\xfe\xfd", bearer_token=tok_a)
            assert r_utf8.status_code == 400
            assert r_utf8.json()["error"]["code"] == -32700

            # 3. 跳过 initialize 携带未知 Mcp-Session-Id -> 404
            r_404 = await raw_post_mcp(
                mcp_app,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "botbod_list_devices", "arguments": {}},
                },
                bearer_token=tok_a,
                session_id="unknown-session-404",
            )
            assert r_404.status_code == 404

            # 4. 用户 A 建会话，用户 B 试图复用该会话 ID -> 404
            r_init_a = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=tok_a)
            assert r_init_a.status_code == 200
            sid_a = r_init_a.headers["mcp-session-id"]
            r_hijack = await raw_post_mcp(
                mcp_app,
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "botbod_list_devices", "arguments": {}},
                },
                bearer_token=tok_b,
                session_id=sid_a,
            )
            assert r_hijack.status_code == 404
    finally:
        await core.shutdown()


async def test_403_scope_and_cross_bot_isolation_zero_device_action(tmp_path: Path) -> None:
    """TC-F16-L2-06 与跨 Bot 越权：HTTP 403 硬拦截，设备端零弹窗、零语音、账本留痕。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        node_id = "node-bot-a-only"
        await register_virtual_device(
            core,
            node_id,
            has_camera=True,
            camera_authorized=True,
            allowed_bots=("bot-a",),
            active_bot_id="bot-a",
        )
        mcp_app = create_mcp_app(core)
        sub = core.subscribe_events(node_id=node_id)

        ro_token = factory.mint_readonly_token(bot_id="bot-a")
        bot_b_full_token = factory.mint_token(subject="bot-b", bot_id="bot-b")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 只读 Scope 逐一越权写工具 -> 全部返回 403 且含 WWW-Authenticate 与 FORBIDDEN_SCOPE
            r_init_ro = await raw_post_mcp(mcp_app, _initialize_payload(), bearer_token=ro_token)
            assert r_init_ro.status_code == 200
            sid_ro = r_init_ro.headers["mcp-session-id"]

            for tool_name, args in (
                ("botbod_speak", {"node_id": node_id, "text": "越权播报"}),
                ("botbod_show_card", {"node_id": node_id, "title": "越权卡片", "body": "内容"}),
                (
                    "botbod_ask_approval",
                    {
                        "node_id": node_id,
                        "action": "x",
                        "title": "越权审批",
                        "summary": "摘要",
                        "risk_level": "high",
                    },
                ),
                ("botbod_capture_snapshot", {"node_id": node_id, "reason": "越权拍照"}),
            ):
                resp = await raw_post_mcp(
                    mcp_app,
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    },
                    bearer_token=ro_token,
                    session_id=sid_ro,
                )
                assert resp.status_code == 403, f"{tool_name} 应返回 403"
                assert "www-authenticate" in resp.headers
                assert resp.json()["code"] == "FORBIDDEN_SCOPE"

            # 2. Bot B 全权限令牌试图触达仅授权给 Bot A 的设备 -> 403
            r_init_b = await raw_post_mcp(
                mcp_app, _initialize_payload(), bearer_token=bot_b_full_token
            )
            assert r_init_b.status_code == 200
            sid_b = r_init_b.headers["mcp-session-id"]

            for args in (
                {
                    "node_id": node_id,
                    "action": "steal",
                    "title": "跨 Bot 越权",
                    "summary": "不得弹窗",
                    "risk_level": "critical",
                },
                {
                    "action": "steal_default",
                    "title": "缺省节点越权",
                    "summary": "不得弹窗",
                    "risk_level": "critical",
                },
            ):
                resp_cross = await raw_post_mcp(
                    mcp_app,
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {"name": "botbod_ask_approval", "arguments": args},
                    },
                    bearer_token=bot_b_full_token,
                    session_id=sid_b,
                )
                assert resp_cross.status_code == 403
                body_cross = resp_cross.json()
                assert body_cross["code"] == "FORBIDDEN_SCOPE"
                assert "POLICY_DENIED" in body_cross["message"]

        await asyncio.sleep(0.05)
        assert sub.qsize == 0, "所有 403 越权拦截绝不能向设备投递任何事件"
        sub.close()
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


async def test_mount_mcp_to_fastapi_no_307_and_lifecycle_isolated(tmp_path: Path) -> None:
    """验证 mount_mcp_to_fastapi 无 307 重定向且不重复调用 core.startup/shutdown。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    startup_calls = 0
    shutdown_calls = 0
    orig_startup = core.startup
    orig_shutdown = core.shutdown

    async def _tracked_startup() -> None:
        nonlocal startup_calls
        startup_calls += 1
        await orig_startup()

    async def _tracked_shutdown() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        await orig_shutdown()

    core.startup = _tracked_startup  # type: ignore[method-assign]
    core.shutdown = _tracked_shutdown  # type: ignore[method-assign]

    await core.startup()
    await register_virtual_device(core, "fastapi-node-01")

    fastapi_app = FastAPI()

    @fastapi_app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    mount_handle = mount_mcp_to_fastapi(fastapi_app, core)

    @contextlib.asynccontextmanager
    async def _combined_lifespan(app: FastAPI):
        async with mount_handle.lifespan(app):
            yield

    fastapi_app.router.lifespan_context = _combined_lifespan

    try:
        async with fastapi_app.router.lifespan_context(fastapi_app):
            # 原始 POST /mcp 绝不返回 307 重定向
            r_health = await raw_post_mcp(
                fastapi_app,
                _initialize_payload(),
                bearer_token=factory.mint_token(),
            )
            assert r_health.status_code == 200
            assert "mcp-session-id" in r_health.headers

            # 官方 ClientSession 挂载调用工具成功
            async with open_mcp_asgi_session(fastapi_app, factory.mint_token()) as sess:
                res = await sess.call_tool("botbod_list_devices", {})
                assert res.is_error is False
                assert len(res.structured_content["devices"]) == 1

            # 确认主 FastAPI 路由 /health 仍正常工作
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=fastapi_app),
                base_url="http://127.0.0.1",
            ) as cli:
                h_resp = await cli.get("/health")
                assert h_resp.status_code == 200
                assert h_resp.json() == {"status": "ok"}

        # MCP 生命周期退出后 core 仍保持运行，未重复调用 startup 或提前 shutdown
        assert startup_calls == 1
        assert shutdown_calls == 0
    finally:
        await core.shutdown()


async def test_real_loopback_uvicorn_streamable_http_roundtrip(tmp_path: Path) -> None:
    """在真实本地回环 TCP 端口运行 create_mcp_app 并使用 streamable_http_client 完成调用。"""
    factory = TokenMintFactory(algorithm="HS256")
    port = _find_free_port()
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    await register_virtual_device(core, "loopback-node-01")

    mcp_app = create_mcp_app(core)
    uv_config = uvicorn.Config(
        mcp_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(uv_config)
    serve_task = asyncio.create_task(server.serve())

    try:
        # 等待真实回环监听就绪
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {factory.mint_token()}"},
            timeout=10.0,
            trust_env=False,
        ) as cli:
            async with streamable_http_client(url, http_client=cli) as (r_s, w_s, *_):
                async with ClientSession(r_s, w_s) as sess:
                    await sess.initialize()
                    res = await sess.call_tool("botbod_list_devices", {"include_guide": True})
                    assert res.is_error is False
                    assert res.structured_content["devices"][0]["node_id"] == "loopback-node-01"

        # 验证未带认证访问真实端口返回 401
        async with httpx2.AsyncClient(
            follow_redirects=False, timeout=5.0, trust_env=False
        ) as raw_cli:
            unauth = await raw_cli.post(url, json=_initialize_payload())
            assert unauth.status_code == 401
            assert "www-authenticate" in unauth.headers
    finally:
        server.should_exit = True
        await serve_task
        await core.shutdown()


async def test_create_mcp_asgi_app_and_middleware_precedence_401_400_404_403(
    tmp_path: Path,
) -> None:
    """验证 create_mcp_asgi_app 独立导出及 401 -> 400 -> 404 -> 403 严格拦截优先级。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        asgi_app = create_mcp_asgi_app(core)
        async with asgi_app.lifespan(asgi_app):  # type: ignore[attr-defined]
            # 1. 同时携带畸形 JSON 与伪造令牌 -> 优先返回 401（而非 400）
            r1 = await raw_post_mcp(
                asgi_app,
                b"{broken-json",
                bearer_token=factory.mint_forged_token(),
            )
            assert r1.status_code == 401

            # 2. 令牌合法 + 畸形 JSON + 未知 Mcp-Session-Id -> 优先返回 400/-32700（而非 404）
            ro_tok = factory.mint_readonly_token()
            r2 = await raw_post_mcp(
                asgi_app,
                b"{broken-json",
                bearer_token=ro_tok,
                session_id="unknown-session",
            )
            assert r2.status_code == 400
            assert r2.json()["error"]["code"] == -32700

            # 3. 令牌合法(缺写Scope) + 合法 JSON + 未知 Mcp-Session-Id -> 优先返回 404（而非 403）
            r3 = await raw_post_mcp(
                asgi_app,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "botbod_speak", "arguments": {"text": "hi"}},
                },
                bearer_token=ro_tok,
                session_id="unknown-session",
            )
            assert r3.status_code == 404

            # 4. 正常建会话并 DELETE 关闭后，复用旧会话 ID -> 返回 404
            r_init = await raw_post_mcp(asgi_app, _initialize_payload(), bearer_token=ro_tok)
            assert r_init.status_code == 200
            sid = r_init.headers["mcp-session-id"]

            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=asgi_app),
                base_url="http://127.0.0.1",
                trust_env=False,
            ) as cli:
                del_resp = await cli.delete(
                    "/mcp",
                    headers={"Authorization": f"Bearer {ro_tok}", "Mcp-Session-Id": sid},
                )
                assert del_resp.status_code in (200, 202, 204)

            r_after_del = await raw_post_mcp(
                asgi_app,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "botbod_list_devices", "arguments": {}},
                },
                bearer_token=ro_tok,
                session_id=sid,
            )
            assert r_after_del.status_code == 404
    finally:
        await core.shutdown()
