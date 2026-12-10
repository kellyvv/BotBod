"""BotBod M2-5 第 2 轮安全红线、跨 Bot 隔离、2 MiB 大图兼容性与边缘加固回归测试。"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import math
import time
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp_test_helpers import (
    ALL_PHYSICAL_SCOPES,
    DeviceResponderScript,
    TokenMintFactory,
    build_isolated_config,
    open_mcp_asgi_session,
    raw_post_mcp,
    register_virtual_device,
    run_virtual_device_responder,
)

from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server import (
    JwtTokenVerifier,
    create_mcp_app,
    create_mcp_asgi_app,
    extract_bot_id,
    load_mcp_contracts,
    mount_mcp_to_fastapi,
)
from botbod_hub.mcp_server.tools import normalize_snapshot_result
from botbod_hub.security.errors import InternalSecurityErrorCode, SecurityPolicyError


def _init_rpc(rpc_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "regression-probe", "version": "1.0.0"},
        },
    }


def _call_rpc(name: str, arguments: dict[str, Any], rpc_id: int = 2) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def test_missing_or_invalid_exp_rejected_401(tmp_path: Path) -> None:
    """高危 1 回归：缺 exp、非有限数值/布尔 exp 的 JWT 与不透明令牌一律拒绝并返 401。"""
    rsa_factory = TokenMintFactory(algorithm="RS256")
    now = int(time.time())

    # 1. 合法签名但缺失 exp 的 RS256 JWT
    no_exp_jwt = jwt.encode(
        {
            "iss": rsa_factory.issuer,
            "aud": rsa_factory.audience,
            "sub": "bot-tester",
            "bot_id": "grok-bot",
            "iat": now,
            "scope": " ".join(ALL_PHYSICAL_SCOPES),
        },
        rsa_factory._signing_key,
        algorithm="RS256",
    )

    # 2. 不透明令牌静态配置缺 exp 与带合法 exp 对照
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=rsa_factory.verification_key,
        extra_sections={
            "mcp": {
                "issuer": rsa_factory.issuer,
                "audience": rsa_factory.audience,
                "opaque_tokens": {
                    "opaque-missing-exp": {
                        "client_id": "grok-bot",
                        "bot_id": "grok-bot",
                        "scopes": list(ALL_PHYSICAL_SCOPES),
                    },
                    "opaque-bool-exp": {
                        "client_id": "grok-bot",
                        "bot_id": "grok-bot",
                        "scopes": list(ALL_PHYSICAL_SCOPES),
                        "exp": True,
                    },
                },
            }
        },
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        mcp_app = create_mcp_app(core)
        async with mcp_app.router.lifespan_context(mcp_app):
            r_no_exp = await raw_post_mcp(mcp_app, _init_rpc(), bearer_token=no_exp_jwt)
            assert r_no_exp.status_code == 401
            assert "www-authenticate" in r_no_exp.headers

            r_opaque_no_exp = await raw_post_mcp(
                mcp_app, _init_rpc(), bearer_token="opaque-missing-exp"
            )
            assert r_opaque_no_exp.status_code == 401

            r_opaque_bool_exp = await raw_post_mcp(
                mcp_app, _init_rpc(), bearer_token="opaque-bool-exp"
            )
            assert r_opaque_bool_exp.status_code == 401

        # 3. 校验器直测：exp 为布尔、字符串、非有限浮点以及自省回调返回 expires_at=None
        verifier = JwtTokenVerifier(
            public_key=rsa_factory.verification_key,
            introspect_fn=lambda tok: (
                AccessToken(token=tok, client_id="c1", scopes=["physical:read"], expires_at=None)
                if tok == "opaque-none-at"
                else {"bot_id": "grok-bot", "scopes": ["physical:read"]}
            ),
        )
        assert await verifier.verify_token(no_exp_jwt) is None
        assert await verifier.verify_token("opaque-none-at") is None
        assert await verifier.verify_token("opaque-dict-no-exp") is None
        for bad_exp in (True, False, "9999999999", math.inf, math.nan):
            bad_tok = jwt.encode(
                {
                    "sub": "tester",
                    "bot_id": "grok-bot",
                    "exp": bad_exp,
                    "scopes": ["physical:read"],
                },
                "botbod-mcp-unit-test-secret-0001",
                algorithm="HS256",
            )
            hs_verifier = JwtTokenVerifier(shared_secret="botbod-mcp-unit-test-secret-0001")
            assert await hs_verifier.verify_token(bad_tok) is None

        # 4. 兜底：若外层传入自定义验签器放出了 expires_at=None 的 AccessToken，中间件仍阻断返 401
        class _BrokenNoExpVerifier(TokenVerifier):
            async def verify_token(self, token: str) -> AccessToken | None:
                return AccessToken(
                    token=token,
                    client_id="grok-bot",
                    scopes=list(ALL_PHYSICAL_SCOPES),
                    expires_at=None,
                )

        broken_app = create_mcp_app(
            core,
            token_verifier=_BrokenNoExpVerifier(),  # type: ignore[arg-type]
        )
        async with broken_app.router.lifespan_context(broken_app):
            r_mid_block = await raw_post_mcp(broken_app, _init_rpc(), bearer_token="any-token")
            assert r_mid_block.status_code == 401
    finally:
        await core.shutdown()


async def test_anonymous_token_without_bot_id_isolated_and_blocked_403(tmp_path: Path) -> None:
    """高危 2 回归：extract_bot_id() 为 None 时绝不枚举私有设备，且中间件第 4 层精准拦截 403。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        # 仅注册绑定了特定 allowed_bots 的私有设备
        await register_virtual_device(
            core,
            "node-a1",
            allowed_bots=("bot-a",),
            active_bot_id="bot-a",
            has_camera=True,
            camera_authorized=True,
        )
        await register_virtual_device(
            core,
            "node-b-only",
            allowed_bots=("bot-b",),
            active_bot_id="bot-b",
        )
        mcp_app = create_mcp_app(core)
        sub_a = core.subscribe_events(node_id="node-a1")
        sub_b = core.subscribe_events(node_id="node-b-only")

        # 构造不含 bot_id/client_id/sub 的合法全作用域匿名令牌
        now = int(time.time())
        anon_jwt = jwt.encode(
            {
                "iss": factory.issuer,
                "aud": factory.audience,
                "iat": now,
                "exp": now + 3600,
                "scope": " ".join(ALL_PHYSICAL_SCOPES),
            },
            factory.shared_secret,
            algorithm="HS256",
        )
        parsed = await JwtTokenVerifier(public_key=factory.verification_key).verify_token(anon_jwt)
        assert parsed is not None
        assert extract_bot_id(parsed) is None

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 库中仅有私有设备时：botbod_list_devices 返回空列表，绝不泄露 node-a1 / node-b-only
            async with open_mcp_asgi_session(mcp_app, anon_jwt) as sess:
                listed = await sess.call_tool("botbod_list_devices", {})
                assert listed.is_error is False
                assert listed.structured_content == {"devices": []}

            # 2. 原始 HTTP POST 校验第 4 层 403 拦截（禁止穿透到工具层返 200）
            r_init = await raw_post_mcp(mcp_app, _init_rpc(), bearer_token=anon_jwt)
            assert r_init.status_code == 200
            sid = r_init.headers["mcp-session-id"]

            # 2a. 显式传入私有 node_id -> 立即返 403
            for tool_name, args in (
                ("botbod_speak", {"node_id": "node-a1", "text": "越权播报"}),
                ("botbod_capture_snapshot", {"node_id": "node-a1", "reason": "越权拍照"}),
                ("botbod_read_sensors", {"node_id": "node-a1"}),
            ):
                r_exp = await raw_post_mcp(
                    mcp_app,
                    _call_rpc(tool_name, args),
                    bearer_token=anon_jwt,
                    session_id=sid,
                )
                assert r_exp.status_code == 403, f"无 bot_id 显式访问私有设备 {tool_name} 应返 403"
                assert r_exp.json()["code"] == "FORBIDDEN_SCOPE"

            # 2b. 省略 node_id 调用可选节点工具，因全库无公共设备 -> 第 4 层立即返 403
            for tool_name, args in (
                ("botbod_speak", {"text": "省略节点穿透尝试"}),
                ("botbod_show_card", {"title": "越权卡片", "body": "内容"}),
                (
                    "botbod_ask_approval",
                    {
                        "action": "steal",
                        "title": "越权审批",
                        "summary": "不得弹窗",
                        "risk_level": "high",
                    },
                ),
            ):
                r_omit = await raw_post_mcp(
                    mcp_app,
                    _call_rpc(tool_name, args),
                    bearer_token=anon_jwt,
                    session_id=sid,
                )
                assert r_omit.status_code == 403, f"无 bot_id 且无公共设备时 {tool_name} 应返 403"
                assert r_omit.json()["code"] == "FORBIDDEN_SCOPE"

            assert sub_a.qsize == 0
            assert sub_b.qsize == 0

            # 3. 混合场景：若存在一台离线公共设备与在线私有设备，省略 node_id 绝不触碰在线私有设备
            await register_virtual_device(core, "node-pub-off", allowed_bots=(), active_bot_id=None)
            core.registry.set_offline("node-pub-off", reason="maintenance")
            async with open_mcp_asgi_session(mcp_app, anon_jwt) as sess:
                r_off = await sess.call_tool("botbod_speak", {"text": "不应选中私有在线设备"})
                assert r_off.is_error is True
                assert r_off.structured_content["code"] == "DEVICE_OFFLINE"
                assert r_off.structured_content["node_id"] == "node-pub-off"

            # 4. 加入在线公共设备后：list_devices 仅见公共设备，省略 node_id 仅路由到公共在线设备
            await register_virtual_device(core, "node-pub-on", allowed_bots=(), active_bot_id=None)
            async with open_mcp_asgi_session(mcp_app, anon_jwt) as sess:
                r_list_pub = await sess.call_tool("botbod_list_devices", {})
                assert r_list_pub.is_error is False
                node_ids = [d["node_id"] for d in r_list_pub.structured_content["devices"]]
                assert node_ids == ["node-pub-on"]

                r_spk_pub = await sess.call_tool("botbod_speak", {"text": "仅播报公共设备"})
                assert r_spk_pub.is_error is False
                assert r_spk_pub.structured_content["node_id"] == "node-pub-on"

        assert sub_a.qsize == 0
        assert sub_b.qsize == 0
        sub_a.close()
        sub_b.close()
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


async def test_anonymous_token_empty_registry_returns_device_not_found(tmp_path: Path) -> None:
    """高危 2 边界：全库 0 台设备时，省略 node_id 允许进入工具层返回 DEVICE_NOT_FOUND。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        mcp_app = create_mcp_app(core)
        now = int(time.time())
        anon_jwt = jwt.encode(
            {
                "iss": factory.issuer,
                "aud": factory.audience,
                "iat": now,
                "exp": now + 3600,
                "scope": " ".join(ALL_PHYSICAL_SCOPES),
            },
            factory.shared_secret,
            algorithm="HS256",
        )
        async with mcp_app.router.lifespan_context(mcp_app):
            async with open_mcp_asgi_session(mcp_app, anon_jwt) as sess:
                r_nf = await sess.call_tool("botbod_speak", {"text": "空库测试"})
                assert r_nf.is_error is True
                assert r_nf.structured_content["code"] == "DEVICE_NOT_FOUND"
    finally:
        await core.shutdown()


async def test_session_bot_id_binding_prevents_cross_bot_reuse_404(tmp_path: Path) -> None:
    """高危 4 回归：同 client_id 与 sub 下不同 bot_id 复用或注销会话均返 404。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        mcp_app = create_mcp_app(core)
        tok_bot_a = factory.mint_token(
            subject="shared-sub",
            bot_id="bot-a",
            extra_claims={"client_id": "shared-gw"},
        )
        tok_bot_b = factory.mint_token(
            subject="shared-sub",
            bot_id="bot-b",
            extra_claims={"client_id": "shared-gw"},
        )
        # 无 bot_id 匿名令牌（extract_bot_id 返回 None）
        now = int(time.time())
        tok_bot_none = jwt.encode(
            {
                "iss": factory.issuer,
                "aud": factory.audience,
                "iat": now,
                "exp": now + 3600,
                "scope": " ".join(ALL_PHYSICAL_SCOPES),
            },
            factory.shared_secret,
            algorithm="HS256",
        )

        async with mcp_app.router.lifespan_context(mcp_app):
            r_init = await raw_post_mcp(mcp_app, _init_rpc(), bearer_token=tok_bot_a)
            assert r_init.status_code == 200
            sid_a = r_init.headers["mcp-session-id"]

            # 同 client_id + 同 sub 但不同 bot_id 尝试 POST 复用会话 -> 必须返回 404
            r_reuse = await raw_post_mcp(
                mcp_app,
                _call_rpc("botbod_list_devices", {}),
                bearer_token=tok_bot_b,
                session_id=sid_a,
            )
            assert r_reuse.status_code == 404

            # 匿名令牌（bot_id=None）尝试 POST 复用会话 -> 必须返回 404
            r_anon_reuse = await raw_post_mcp(
                mcp_app,
                _call_rpc("botbod_list_devices", {}),
                bearer_token=tok_bot_none,
                session_id=sid_a,
            )
            assert r_anon_reuse.status_code == 404

            # bot-b 尝试 DELETE 关闭 bot-a 的会话 -> 必须返回 404 且不能破坏 bot-a 会话
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=mcp_app),
                base_url="http://127.0.0.1",
                trust_env=False,
            ) as cli:
                del_b = await cli.delete(
                    "/mcp",
                    headers={"Authorization": f"Bearer {tok_bot_b}", "Mcp-Session-Id": sid_a},
                )
                assert del_b.status_code == 404

                # 原主 bot-a 仍可正常调用
                r_ok = await raw_post_mcp(
                    mcp_app,
                    _call_rpc("botbod_list_devices", {}),
                    bearer_token=tok_bot_a,
                    session_id=sid_a,
                )
                assert r_ok.status_code == 200

                # 原主 bot-a 正常 DELETE 后清理绑定，再次访问返 404
                del_a = await cli.delete(
                    "/mcp",
                    headers={"Authorization": f"Bearer {tok_bot_a}", "Mcp-Session-Id": sid_a},
                )
                assert del_a.status_code in (200, 202, 204)

                r_after = await raw_post_mcp(
                    mcp_app,
                    _call_rpc("botbod_list_devices", {}),
                    bearer_token=tok_bot_a,
                    session_id=sid_a,
                )
                assert r_after.status_code == 404
    finally:
        await core.shutdown()


async def test_default_json_response_supports_2mib_snapshot_and_sse_override(
    tmp_path: Path,
) -> None:
    """高危兼容性 5 回归：默认 json_response=True 支持 2 MiB 大图，并保留 SSE 切换。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-cam-2mib"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        camera_authorized_nodes=(node_id,),
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(
            core,
            node_id,
            has_camera=True,
            camera_authorized=True,
        )
        # 恰好 2 MiB（2097152 字节）合法 JPEG 载荷
        payload_2mib = b"\xff\xd8\xff\xe0" + (b"\xaa" * (2 * 1024 * 1024 - 6)) + b"\xff\xd9"
        assert len(payload_2mib) == 2097152
        expected_sha256 = hashlib.sha256(payload_2mib).hexdigest()
        b64_2mib = base64.b64encode(payload_2mib).decode("ascii")

        cam_script = DeviceResponderScript(
            camera_handler=lambda _p: {
                "captured": True,
                "mime_type": "image/jpeg",
                "image_base64": b64_2mib,
                "byte_length": len(payload_2mib),
                "image_sha256": expected_sha256,
                "led_indicator_lit": True,
            }
        )

        # 1. 验证 create_mcp_app 默认配置下真实 streamable_http_client 回传完整 2 MiB 照片
        mcp_app = create_mcp_app(core)
        async with run_virtual_device_responder(core, node_id=node_id, script=cam_script):
            async with mcp_app.router.lifespan_context(mcp_app):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    res = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {"node_id": node_id, "reason": "2MiB大图兼容性测试"},
                    )
                    assert res.is_error is False, f"2 MiB 拍照返回错误: {res.content}"
                    out = res.structured_content
                    assert out["byte_length"] == 2097152
                    assert out["image_sha256"] == expected_sha256
                    assert out["led_indicator_lit"] is True
                    contracts.tools["botbod_capture_snapshot"].output_validator.validate(out)

        # 2. 验证 create_mcp_asgi_app 与 mount_mcp_to_fastapi 默认均支持 2 MiB 大图
        asgi_app = create_mcp_asgi_app(core)
        async with run_virtual_device_responder(core, node_id=node_id, script=cam_script):
            async with asgi_app.lifespan(asgi_app):  # type: ignore[attr-defined]
                async with open_mcp_asgi_session(asgi_app, factory.mint_token()) as sess:
                    res_asgi = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {"node_id": node_id, "reason": "ASGI 2MiB"},
                    )
                    assert res_asgi.is_error is False
                    assert res_asgi.structured_content["byte_length"] == 2097152

        fastapi_app = FastAPI()
        mount_handle = mount_mcp_to_fastapi(fastapi_app, core)
        async with run_virtual_device_responder(core, node_id=node_id, script=cam_script):
            async with mount_handle.lifespan(fastapi_app):
                async with open_mcp_asgi_session(fastapi_app, factory.mint_token()) as sess:
                    res_fa = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {"node_id": node_id, "reason": "FastAPI 2MiB"},
                    )
                    assert res_fa.is_error is False
                    assert res_fa.structured_content["byte_length"] == 2097152

        # 3. 验证显式参数或 extra_sections['mcp']['json_response']=False 可切换回 SSE 模式
        cfg_sse = build_isolated_config(
            tmp_path / "sse_cfg",
            oauth_public_key=factory.verification_key,
            extra_sections={"mcp": {"json_response": False}},
        )
        core_sse = HubCore(cfg_sse)
        await core_sse.startup()
        try:
            app_sse = create_mcp_app(core_sse)
            async with app_sse.router.lifespan_context(app_sse):
                r_sse = await raw_post_mcp(
                    app_sse,
                    _init_rpc(),
                    bearer_token=factory.mint_token(),
                )
                assert r_sse.status_code == 200
                assert "text/event-stream" in r_sse.headers.get("content-type", "")
        finally:
            await core_sse.shutdown()

        app_param_sse = create_mcp_app(core, json_response=False)
        async with app_param_sse.router.lifespan_context(app_param_sse):
            r_param_sse = await raw_post_mcp(
                app_param_sse,
                _init_rpc(),
                bearer_token=factory.mint_token(),
            )
            assert r_param_sse.status_code == 200
            assert "text/event-stream" in r_param_sse.headers.get("content-type", "")
    finally:
        await core.shutdown()


async def test_whitespace_node_id_malformed_byte_length_and_led_missing_fail_closed(
    tmp_path: Path,
) -> None:
    """边缘加固 1/2 与拍照亮灯契约：空白 node_id、非整型长度与缺亮灯字段全闭锁。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-edge-01"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        camera_authorized_nodes=(node_id,),
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(
            core,
            node_id,
            has_camera=True,
            camera_authorized=True,
            sensors=("temperature_c",),
        )
        mcp_app = create_mcp_app(core)
        sub = core.subscribe_events(node_id=node_id)

        async with mcp_app.router.lifespan_context(mcp_app):
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                # 1. 边缘加固 1：传空白 node_id 必须返回 POLICY_BLOCKED，绝不退化为默认设备
                for tool_name, args in (
                    ("botbod_speak", {"node_id": "   ", "text": "空白节点"}),
                    ("botbod_show_card", {"node_id": "\t\n ", "title": "标题", "body": "正文"}),
                    (
                        "botbod_ask_approval",
                        {
                            "node_id": "  ",
                            "action": "act",
                            "title": "t",
                            "summary": "s",
                            "risk_level": "low",
                        },
                    ),
                    ("botbod_capture_snapshot", {"node_id": "   ", "reason": "拍照"}),
                    ("botbod_read_sensors", {"node_id": " \t "}),
                ):
                    r_ws = await sess.call_tool(tool_name, args)
                    assert r_ws.is_error is True, f"{tool_name} 空白 node_id 必须被拦截"
                    assert r_ws.structured_content["code"] == "POLICY_BLOCKED"
                    contracts.error_validator.validate(r_ws.structured_content)

            assert sub.qsize == 0, "空白 node_id 拦截绝不能向默认设备派发任何事件"
            sub.close()

            # 2. 边缘加固 2：设备回传畸形非整型 byte_length 触发 POLICY_BLOCKED 闭锁
            raw_img = b"\xff\xd8\xff\xe0EDGE_IMG\xff\xd9"
            for bad_len in ("999999", True, 12.5):
                bad_len_script = DeviceResponderScript(
                    camera_handler=lambda _p, bl=bad_len: {
                        "captured": True,
                        "mime_type": "image/jpeg",
                        "image_base64": base64.b64encode(raw_img).decode("ascii"),
                        "byte_length": bl,
                        "image_sha256": hashlib.sha256(raw_img).hexdigest(),
                        "led_indicator_lit": True,
                    }
                )
                async with run_virtual_device_responder(
                    core, node_id=node_id, script=bad_len_script
                ):
                    async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                        r_bad_len = await sess.call_tool(
                            "botbod_capture_snapshot",
                            {"node_id": node_id, "reason": "畸形长度测试"},
                        )
                        assert r_bad_len.is_error is True
                        assert r_bad_len.structured_content["code"] == "POLICY_BLOCKED"
                        contracts.error_validator.validate(r_bad_len.structured_content)

            # 3. 拍照亮灯全链路测试：缺失或非 True 的 led_indicator_lit 闭锁返 CAMERA_DISABLED
            for bad_led_payload in (
                {
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(raw_img).decode("ascii"),
                    "byte_length": len(raw_img),
                    "image_sha256": hashlib.sha256(raw_img).hexdigest(),
                },
                {
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(raw_img).decode("ascii"),
                    "led_indicator_lit": False,
                },
                {
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(raw_img).decode("ascii"),
                    "led_indicator_lit": 1,
                },
                {
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(raw_img).decode("ascii"),
                    "led_indicator_lit": "true",
                },
            ):
                missing_led_script = DeviceResponderScript(
                    camera_handler=lambda _p, payload=bad_led_payload: dict(payload)
                )
                async with run_virtual_device_responder(
                    core, node_id=node_id, script=missing_led_script
                ):
                    async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                        r_led = await sess.call_tool(
                            "botbod_capture_snapshot",
                            {"node_id": node_id, "reason": "缺失亮灯字段闭锁验证"},
                        )
                        assert r_led.is_error is True
                        assert r_led.structured_content["code"] == "CAMERA_DISABLED"
                        contracts.error_validator.validate(r_led.structured_content)

                # 同步直测 tools.normalize_snapshot_result 模块门控双保险
                with pytest.raises(SecurityPolicyError) as exc_info:
                    normalize_snapshot_result(
                        bad_led_payload,
                        node_id=node_id,
                        ledger=core.ledger,
                    )
                assert exc_info.value.internal_code == InternalSecurityErrorCode.CAMERA_DISABLED

        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


async def test_x509_cert_and_non_public_pem_rejected_from_hmac_pool() -> None:
    """边缘加固 3 回归：X.509 证书与非公钥 PEM 绝不放入 _hmac_secrets 对称密钥池。"""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "botbod.test")])
    now_dt = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now_dt - datetime.timedelta(minutes=1))
        .not_valid_after(now_dt + datetime.timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    # 1. X.509 证书可提取非对称公钥且绝不进入对称 HMAC 密钥池
    verifier = JwtTokenVerifier(public_key=cert_pem)
    assert verifier._hmac_secrets == []
    assert len(verifier._asymmetric_keys) == 1

    # 2. 用证书 PEM 文本作为 HS256 密钥签发混淆令牌必须被拒绝
    def _b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    hdr_b64 = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    pl_b64 = _b64url(
        json.dumps(
            {
                "sub": "attacker",
                "bot_id": "grok-bot",
                "scopes": list(ALL_PHYSICAL_SCOPES),
                "exp": int(time.time()) + 3600,
            }
        ).encode("utf-8")
    )
    sig_b64 = _b64url(
        hmac.new(cert_pem.encode("utf-8"), f"{hdr_b64}.{pl_b64}".encode("ascii"), hashlib.sha256)
        .digest()
    )
    assert await verifier.verify_token(f"{hdr_b64}.{pl_b64}.{sig_b64}") is None

    # 3. 对应私钥签发的合法 RS256 令牌仍可正常通过验签
    valid_rs256 = jwt.encode(
        {
            "sub": "legit",
            "bot_id": "grok-bot",
            "scopes": ["physical:read"],
            "exp": int(time.time()) + 3600,
        },
        private_key,
        algorithm="RS256",
    )
    verified = await verifier.verify_token(valid_rs256)
    assert verified is not None
    assert extract_bot_id(verified) == "grok-bot"

    # 4. 非公钥、非证书的 PEM 块（如私钥 PEM）必须直接抛出 ValueError 拒绝加载
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    with pytest.raises(ValueError):
        JwtTokenVerifier(public_key=priv_pem)
