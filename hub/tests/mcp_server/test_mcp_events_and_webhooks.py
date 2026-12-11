"""BotBod MCP 2.0（2026-07-28）事件订阅、Standard Webhooks 签名投递与 OpenAI Dots 端到端测试。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp_test_helpers import (
    DeviceResponderScript,
    TokenMintFactory,
    build_isolated_config,
    raw_post_mcp,
    register_virtual_device,
    run_virtual_device_responder,
)

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import TurnContext, TurnModality
from botbod_hub.mcp_server import (
    MAX_EVENT_PAYLOAD_BYTES,
    MCP_EVENTS_EXTENSION_ID,
    MCP_EVENTS_PROTOCOL_VERSION,
    McpEventManager,
    McpEventsConfig,
    build_standard_webhook_headers,
    create_mcp_app,
    parse_webhook_secret,
    sign_standard_webhook,
    validate_webhook_url,
    verify_standard_webhook_signature,
)
from botbod_hub.registry.models import DeviceProtocol, DeviceRegistrationInput

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTERS_DIR = REPO_ROOT / "adapters"

TEST_WHSEC_A = "whsec_" + base64.b64encode(b"botbod-dots-webhook-secret-key-01").decode("ascii")
TEST_WHSEC_B = "whsec_" + base64.b64encode(b"botbod-dots-webhook-secret-key-02").decode("ascii")


def _modern_meta(extra_extensions: dict[str, Any] | None = None) -> dict[str, Any]:
    exts = {MCP_EVENTS_EXTENSION_ID: {}}
    if extra_extensions:
        exts.update(extra_extensions)
    return {
        "io.modelcontextprotocol/protocolVersion": MCP_EVENTS_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {"extensions": exts},
        "io.modelcontextprotocol/clientInfo": {"name": "openai-dots-test", "version": "1.0.0"},
    }


async def _post_modern_mcp(
    asgi_app: Any,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    bearer_token: str | None,
    rpc_id: int = 1,
    mcp_path: str = "/mcp",
    extra_headers: dict[str, str] | None = None,
) -> httpx2.Response:
    merged_params = dict(params or {})
    merged_params.setdefault("_meta", _modern_meta())
    body = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": method,
        "params": merged_params,
    }
    headers: dict[str, str] = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": MCP_EVENTS_PROTOCOL_VERSION,
        "Mcp-Method": method,
    }
    if method == "tools/call" and isinstance(merged_params.get("name"), str):
        headers["Mcp-Name"] = merged_params["name"]
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if extra_headers:
        headers.update(extra_headers)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=asgi_app),
        base_url="http://127.0.0.1",
        follow_redirects=False,
        timeout=10.0,
        trust_env=False,
    ) as client:
        return await client.post(
            mcp_path,
            content=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers=headers,
        )


def _legacy_init_rpc(rpc_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "legacy-mcp-client", "version": "1.0.0"},
        },
    }


# =====================================================================
# 1. Standard Webhooks 签名/验签与 SSRF URL 校验单元测试
# =====================================================================


def test_standard_webhooks_signing_verification_and_edge_cases() -> None:
    """精确对拍 Standard Webhooks HMAC-SHA256 签名公式、时间窗、多签名轮转与畸形密钥拦截。"""
    raw_secret_bytes = b"0123456789abcdef0123456789abcdef"
    secret = "whsec_" + base64.b64encode(raw_secret_bytes).decode("ascii")
    assert parse_webhook_secret(secret) == raw_secret_bytes
    # 兼容省略末尾 '=' 填充的合法 Base64
    unpadded_secret = "whsec_" + base64.b64encode(b"ten-bytes!").decode("ascii").rstrip("=")
    assert parse_webhook_secret(unpadded_secret) == b"ten-bytes!"

    raw_body = (
        b'{"type":"event","name":"hardware.voice_message",'
        b'"data":{"text":"\xe4\xbd\xa0\xe5\xa5\xbd"}}'
    )
    msg_id = "msg_test_exact_001"
    ts = 1765000000

    # 与独立手工公式逐字节一致
    expected_mac = hmac.new(
        raw_secret_bytes,
        f"{msg_id}.{ts}.".encode() + raw_body,
        hashlib.sha256,
    ).digest()
    expected_sig = "v1," + base64.b64encode(expected_mac).decode("ascii")
    actual_sig = sign_standard_webhook(
        secret=secret,
        webhook_id=msg_id,
        webhook_timestamp=ts,
        raw_body=raw_body,
    )
    assert actual_sig == expected_sig

    headers = build_standard_webhook_headers(
        subscription_id="sub_abc123",
        secret=secret,
        raw_body=raw_body,
        webhook_id=msg_id,
        timestamp=ts,
    )
    assert headers["Content-Type"] == "application/json"
    assert headers["webhook-id"] == msg_id
    assert headers["webhook-timestamp"] == str(ts)
    assert headers["webhook-signature"] == expected_sig
    assert headers["X-MCP-Subscription-Id"] == "sub_abc123"

    # 正常验签与多密钥轮转空格分隔格式
    assert verify_standard_webhook_signature(
        secret=secret, headers=headers, raw_body=raw_body, now=ts + 10
    )
    rotated_headers = dict(headers)
    rotated_headers["webhook-signature"] = f"v1,invalidSig== {expected_sig}"
    assert verify_standard_webhook_signature(
        secret=secret, headers=rotated_headers, raw_body=raw_body, now=ts + 10
    )

    # 篡改载荷、篡改时间戳、超 5 分钟重放窗口、错误密钥、非 v1 版本必须全部失败
    assert not verify_standard_webhook_signature(
        secret=secret, headers=headers, raw_body=raw_body + b" ", now=ts + 10
    )
    assert not verify_standard_webhook_signature(
        secret=secret, headers=headers, raw_body=raw_body, now=ts + 301
    )
    assert not verify_standard_webhook_signature(
        secret=TEST_WHSEC_B, headers=headers, raw_body=raw_body, now=ts
    )
    wrong_ver = dict(headers, **{"webhook-signature": "v2," + expected_sig.split(",", 1)[1]})
    assert not verify_standard_webhook_signature(
        secret=secret, headers=wrong_ver, raw_body=raw_body, now=ts
    )

    # 非法密钥格式必须明确拒绝
    for bad_secret in (
        "",
        "plain-secret-no-prefix",
        "whsec_",
        "whsec_not*base64!",
        "whsec_" + base64.b64encode(b"short").decode("ascii"),
    ):
        with pytest.raises(ValueError):
            parse_webhook_secret(bad_secret)


def test_webhook_url_ssrf_and_scheme_validation() -> None:
    """默认仅放行公网 HTTPS，严防环回、私网、云元数据 IP、IPv4 映射 IPv6 与内嵌凭据绕过。"""
    assert (
        validate_webhook_url("https://dots.openai.example/hooks/mcp?k=1")
        == "https://dots.openai.example/hooks/mcp?k=1"
    )

    for bad_url in (
        "",
        "http://dots.openai.example/hook",
        "ftp://dots.openai.example/hook",
        "file:///etc/passwd",
        "https://user:pass@dots.openai.example/hook",
        "https://dots.openai.example/hook\r\nX-Injected: 1",
        "https://localhost/hook",
        "https://sub.localhost/hook",
        "https://botbod.local/hook",
        "https://metadata.internal/hook",
        "https://127.0.0.1/hook",
        "https://[::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://10.0.0.5/hook",
        "https://172.16.1.8/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://0.0.0.0/hook",
    ):
        with pytest.raises(ValueError, match="."):
            validate_webhook_url(bad_url)

    # 显式开启内网与 HTTP 允许或白名单主机时可控放行
    assert (
        validate_webhook_url(
            "http://127.0.0.1:9000/hook",
            allow_insecure_http=True,
            allow_private_urls=True,
        )
        == "http://127.0.0.1:9000/hook"
    )
    assert (
        validate_webhook_url(
            "https://internal-agent.local/hook",
            allowed_hosts=frozenset({"internal-agent.local"}),
        )
        == "https://internal-agent.local/hook"
    )


# =====================================================================
# 2. MCP 2.0（2026-07-28）与旧版握手双时代协议联调 + 全量安全红线
# =====================================================================


async def test_mcp_2_0_discover_events_list_subscribe_deliver_renew_unsubscribe(
    tmp_path: Path,
) -> None:
    """验证 2026-07-28 无状态模式：discover 能力声明、6 工具冻结、events 完整生命周期与签名投递。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    received: list[dict[str, Any]] = []

    def _webhook_handler(request: httpx.Request) -> httpx.Response:
        received.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "raw_body": bytes(request.content),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"ok": True})

    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(retry_base_delay_s=0.01, page_size=3),
        http_transport=httpx.MockTransport(_webhook_handler),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(
            core,
            "esp32-dots-01",
            allowed_bots=("openai-dots-mcp",),
            active_bot_id="openai-dots-mcp",
        )
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        dots_token = factory.mint_token(subject="dots-agent", bot_id="openai-dots-mcp")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. MCP 2.0 (2026-07-28) server/discover：无需 initialize 与 Mcp-Session-Id
            r_disc = await _post_modern_mcp(mcp_app, "server/discover", bearer_token=dots_token)
            assert r_disc.status_code == 200, r_disc.text
            disc_res = r_disc.json()["result"]
            assert MCP_EVENTS_PROTOCOL_VERSION in disc_res["supportedVersions"]
            ext_caps = disc_res["capabilities"]["extensions"][MCP_EVENTS_EXTENSION_ID]
            assert ext_caps["version"] == MCP_EVENTS_PROTOCOL_VERSION
            assert ext_caps["deliveryModes"] == ["webhook"]
            assert ext_caps["webhookSignature"]["standard"] == "standard-webhooks"
            assert "X-MCP-Subscription-Id" in ext_caps["webhookSignature"]["headers"]
            assert disc_res["resultType"] == "complete"
            assert "io.modelcontextprotocol/serverInfo" in disc_res["_meta"]

            # 2. 原 /mcp 物理工具列表依然严格保持 6 项冻结契约
            r_tools = await _post_modern_mcp(mcp_app, "tools/list", bearer_token=dots_token)
            assert r_tools.status_code == 200
            assert len(r_tools.json()["result"]["tools"]) == 6

            # 3. events/list 分页完整枚举 5 类物理硬件事件
            r_p1 = await _post_modern_mcp(mcp_app, "events/list", bearer_token=dots_token, rpc_id=2)
            assert r_p1.status_code == 200, r_p1.text
            p1 = r_p1.json()["result"]
            assert len(p1["events"]) == 3
            assert p1.get("nextCursor") == "evpage_3"

            r_p2 = await _post_modern_mcp(
                mcp_app,
                "events/list",
                {"cursor": p1["nextCursor"]},
                bearer_token=dots_token,
                rpc_id=3,
            )
            assert r_p2.status_code == 200, r_p2.text
            p2 = r_p2.json()["result"]
            assert "nextCursor" not in p2
            all_events = p1["events"] + p2["events"]
            names = [e["name"] for e in all_events]
            assert names == [
                "hardware.voice_message",
                "hardware.device_status",
                "hardware.approval_prompt",
                "hardware.approval_resolved",
                "hardware.bot_switched",
            ]
            for ev_item in all_events:
                assert ev_item["deliveryModes"] == ["webhook"]
                assert ev_item["inputSchema"]["type"] == "object"
                assert ev_item["payloadSchema"]["type"] == "object"

            # 4. events/subscribe 订阅 hardware.voice_message（不泄露 secret）
            r_sub = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "arguments": {"node_id": "esp32-dots-01"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.openai.example/v1/mcp/events",
                        "secret": TEST_WHSEC_A,
                    },
                    "ttlMs": 120000,
                },
                bearer_token=dots_token,
                rpc_id=4,
            )
            assert r_sub.status_code == 200, r_sub.text
            assert TEST_WHSEC_A not in r_sub.text
            sub_res = r_sub.json()["result"]
            sub_id = sub_res["subscriptionId"]
            assert sub_id.startswith("sub_")
            assert sub_res["status"] == "active"
            assert sub_res["delivery"] == {
                "mode": "webhook",
                "url": "https://dots.openai.example/v1/mcp/events",
            }
            assert sub_res["truncated"] is False
            assert sub_res["cursor"].startswith("cur_")
            assert sub_res["expiresAt"].endswith("Z")
            assert sub_res["refreshBefore"].endswith("Z")

            # 5. 触发硬件主动语音入箱 -> 立即通过 Standard Webhooks 签名 POST 投递
            core.voice_inbox.push_message(
                bot_id="openai-dots-mcp",
                node_id="esp32-dots-01",
                session_id="sess-dots-1",
                turn_id="turn-dots-1",
                task_id="task-dots-1",
                text="帮我总结一下今天的未读邮件",
            )
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            assert len(received) == 1
            hit = received[0]
            assert hit["url"] == "https://dots.openai.example/v1/mcp/events"
            hdrs_lower = {k.lower(): v for k, v in hit["headers"].items()}
            assert hdrs_lower["x-mcp-subscription-id"] == sub_id
            assert hdrs_lower["webhook-id"].startswith("msg_")
            assert hdrs_lower["webhook-signature"].startswith("v1,")
            assert verify_standard_webhook_signature(
                secret=TEST_WHSEC_A,
                headers=hit["headers"],
                raw_body=hit["raw_body"],
            )
            payload = hit["json"]
            assert payload["type"] == "event"
            assert payload["subscriptionId"] == sub_id
            assert payload["name"] == "hardware.voice_message"
            assert payload["eventId"].startswith("evt_")
            assert payload["cursor"].startswith("cur_")
            assert payload["data"]["text"] == "帮我总结一下今天的未读邮件"
            assert payload["data"]["node_id"] == "esp32-dots-01"
            assert payload["data"]["bot_id"] == "openai-dots-mcp"

            # 6. 同主体续期（并支持轮换新的 whsec_ 签名密钥）
            r_renew = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "subscriptionId": sub_id,
                    "name": "hardware.voice_message",
                    "arguments": {"node_id": "esp32-dots-01"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.openai.example/v1/mcp/events",
                        "secret": TEST_WHSEC_B,
                    },
                    "ttlMs": 300000,
                },
                bearer_token=dots_token,
                rpc_id=5,
            )
            assert r_renew.status_code == 200, r_renew.text
            assert r_renew.json()["result"]["subscriptionId"] == sub_id
            assert TEST_WHSEC_B not in r_renew.text

            core.voice_inbox.push_message(
                bot_id="openai-dots-mcp",
                node_id="esp32-dots-01",
                session_id="sess-dots-1",
                turn_id="turn-dots-2",
                task_id="task-dots-2",
                text="轮换密钥后的第二条语音",
            )
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            assert len(received) == 2
            assert verify_standard_webhook_signature(
                secret=TEST_WHSEC_B,
                headers=received[1]["headers"],
                raw_body=received[1]["raw_body"],
            )
            assert not verify_standard_webhook_signature(
                secret=TEST_WHSEC_A,
                headers=received[1]["headers"],
                raw_body=received[1]["raw_body"],
            )

            # 7. events/unsubscribe 退订后不再投递；重复退订返回 -32602 SUBSCRIPTION_NOT_FOUND
            r_unsub = await _post_modern_mcp(
                mcp_app,
                "events/unsubscribe",
                {"subscriptionId": sub_id},
                bearer_token=dots_token,
                rpc_id=6,
            )
            assert r_unsub.status_code == 200, r_unsub.text
            assert r_unsub.json()["result"]["unsubscribed"] is True
            assert ev_mgr.subscription_count == 0

            core.voice_inbox.push_message(
                bot_id="openai-dots-mcp",
                node_id="esp32-dots-01",
                session_id="sess-dots-1",
                turn_id="turn-dots-3",
                task_id="task-dots-3",
                text="退订后不应投递",
            )
            await asyncio.sleep(0.05)
            assert len(received) == 2

            r_unsub_again = await _post_modern_mcp(
                mcp_app,
                "events/unsubscribe",
                {"subscriptionId": sub_id},
                bearer_token=dots_token,
                rpc_id=7,
            )
            assert r_unsub_again.status_code == 400
            err_obj = r_unsub_again.json()["error"]
            assert err_obj["code"] == -32602
            assert err_obj["data"]["code"] == "SUBSCRIPTION_NOT_FOUND"

        # 8. 核验脱敏摘要与审计账本零密钥原文泄露，且防篡改哈希链完整
        assert TEST_WHSEC_A not in json.dumps(ev_mgr.list_subscriptions_summary())
        ledger_raw = cfg.audit_ledger_path.read_text(encoding="utf-8")
        assert TEST_WHSEC_A not in ledger_raw
        assert TEST_WHSEC_B not in ledger_raw
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


async def test_legacy_handshake_session_also_exposes_events_extension(tmp_path: Path) -> None:
    """验证旧版握手协议（2025-03-26 + Mcp-Session-Id）同样暴露扩展能力并支持完整事件订阅。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    delivered: list[dict[str, Any]] = []
    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(retry_base_delay_s=0.01),
        http_transport=httpx.MockTransport(
            lambda req: (
                delivered.append(json.loads(req.content.decode("utf-8"))),
                httpx.Response(200),
            )[1]
        ),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(core, "esp32-legacy-01", active_bot_id="legacy-bot")
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        tok = factory.mint_token(subject="legacy-user", bot_id="legacy-bot")

        async with mcp_app.router.lifespan_context(mcp_app):
            r_init = await raw_post_mcp(mcp_app, _legacy_init_rpc(), bearer_token=tok)
            assert r_init.status_code == 200
            sid = r_init.headers["mcp-session-id"]
            # 旧版握手协议（2025-03-26）保留规范兼容握手，同时在同会话中兼容直接调用 events/*

            r_list = await raw_post_mcp(
                mcp_app,
                {"jsonrpc": "2.0", "id": 2, "method": "events/list", "params": {}},
                bearer_token=tok,
                session_id=sid,
            )
            assert r_list.status_code == 200
            assert len(r_list.json()["result"]["events"]) == 5

            r_sub = await raw_post_mcp(
                mcp_app,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "events/subscribe",
                    "params": {
                        "name": "hardware.voice_message",
                        "delivery": {
                            "type": "webhook",
                            "url": "https://legacy-agent.example/hook",
                            "secret": TEST_WHSEC_A,
                        },
                    },
                },
                bearer_token=tok,
                session_id=sid,
            )
            assert r_sub.status_code == 200, r_sub.text
            sub_id = r_sub.json()["result"]["subscriptionId"]

            core.voice_inbox.push_message(
                bot_id="legacy-bot",
                node_id="esp32-legacy-01",
                session_id="s1",
                turn_id="t1",
                task_id="k1",
                text="旧握手会话也能收到事件",
            )
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            assert len(delivered) == 1
            assert delivered[0]["subscriptionId"] == sub_id
            assert delivered[0]["data"]["text"] == "旧握手会话也能收到事件"
    finally:
        await core.shutdown()


async def test_events_security_boundaries_scope_cross_bot_anonymous_mic_and_nonce_redaction(
    tmp_path: Path,
) -> None:
    """全面压测 401/403 作用域、跨 Bot 与匿名隔离、禁止静默开麦、禁泄 nonce_token 与畸形参数。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    received_by_url: dict[str, list[dict[str, Any]]] = {}

    def _handler(req: httpx.Request) -> httpx.Response:
        bucket = received_by_url.setdefault(str(req.url), [])
        bucket.append(
            {
                "headers": dict(req.headers),
                "raw": bytes(req.content),
                "json": json.loads(req.content.decode("utf-8")),
            }
        )
        return httpx.Response(200)

    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(retry_base_delay_s=0.01),
        http_transport=httpx.MockTransport(_handler),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(
            core,
            "node-priv-a",
            allowed_bots=("bot-a",),
            active_bot_id="bot-a",
        )
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)

        tok_a = factory.mint_token(subject="u-a", bot_id="bot-a")
        tok_b = factory.mint_token(subject="u-b", bot_id="bot-b")
        tok_no_read = factory.mint_token(scopes=("physical:speak",), subject="u-nr", bot_id="bot-a")
        tok_anon = factory.mint_token(subject="", bot_id=None)

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 无令牌 -> 401
            r_401 = await _post_modern_mcp(mcp_app, "events/list", bearer_token=None)
            assert r_401.status_code == 401

            # 2. 缺 physical:read 作用域 -> 传输前 403 FORBIDDEN_SCOPE
            for ev_method in ("events/list", "events/subscribe", "events/unsubscribe"):
                r_403 = await _post_modern_mcp(
                    mcp_app,
                    ev_method,
                    {"subscriptionId": "sub_1"} if ev_method == "events/unsubscribe" else {},
                    bearer_token=tok_no_read,
                )
                assert r_403.status_code == 403
                assert r_403.json()["code"] == "FORBIDDEN_SCOPE"
                assert "www-authenticate" in r_403.headers

            # 3. 跨 Bot 显式订阅私有设备 -> 传输前 403 硬拦截，且绝不泄露 secret 至审计账本
            r_cross_dev = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.device_status",
                    "arguments": {"node_id": "node-priv-a"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-b.example/hook",
                        "secret": TEST_WHSEC_B,
                    },
                },
                bearer_token=tok_b,
            )
            assert r_cross_dev.status_code == 403

            # 4. 匿名无 bot_id 令牌显式订阅私有设备 -> 403
            r_anon_dev = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.device_status",
                    "arguments": {"node_id": "node-priv-a"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://anon.example/hook",
                        "secret": TEST_WHSEC_B,
                    },
                },
                bearer_token=tok_anon,
            )
            assert r_anon_dev.status_code == 403

            # 5. 远程静默开麦违禁参数、未知事件、布尔 ttlMs、SSRF URL、非法 secret 全部硬拒
            bad_cases = [
                {
                    "name": "hardware.voice_message",
                    "arguments": {"open_mic": True},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/hook",
                        "secret": TEST_WHSEC_A,
                    },
                },
                {
                    "name": "hardware.nonexistent",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/hook",
                        "secret": TEST_WHSEC_A,
                    },
                },
                {
                    "name": "hardware.voice_message",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://169.254.169.254/latest/meta-data",
                        "secret": TEST_WHSEC_A,
                    },
                },
                {
                    "name": "hardware.voice_message",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/hook",
                        "secret": "not_whsec_secret",
                    },
                },
                {
                    "name": "hardware.voice_message",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/hook",
                        "secret": TEST_WHSEC_A,
                    },
                    "ttlMs": True,
                },
            ]
            for idx, bad_p in enumerate(bad_cases, start=10):
                r_bad = await _post_modern_mcp(
                    mcp_app, "events/subscribe", bad_p, bearer_token=tok_a, rpc_id=idx
                )
                assert r_bad.status_code == 400, f"用例 {idx} 应拒绝: {r_bad.text}"
                assert r_bad.json()["error"]["code"] == -32602

            # 6. bot-a、bot-b 与匿名分别全局订阅（不传 node_id），验证跨 Bot 与审批 nonce_token 脱敏
            r_sub_a_voice = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/voice",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok_a,
            )
            sub_a_id = r_sub_a_voice.json()["result"]["subscriptionId"]

            r_sub_a_prompt = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.approval_prompt",
                    "arguments": {"risk_levels": ["high", "critical"]},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/approval-prompt",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok_a,
            )
            assert r_sub_a_prompt.status_code == 200

            r_sub_a_res = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.approval_resolved",
                    "arguments": {"decisions": ["approve"]},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://bot-a.example/approval-resolved",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok_a,
            )
            assert r_sub_a_res.status_code == 200

            for extra_tok, url_tag in (
                (tok_b, "https://bot-b.example/leak-check"),
                (tok_anon, "https://anon.example/leak-check"),
            ):
                for ev_n in ("hardware.voice_message", "hardware.approval_prompt"):
                    r_other = await _post_modern_mcp(
                        mcp_app,
                        "events/subscribe",
                        {
                            "name": ev_n,
                            "delivery": {
                                "mode": "webhook",
                                "url": url_tag,
                                "secret": TEST_WHSEC_B,
                            },
                        },
                        bearer_token=extra_tok,
                    )
                    assert r_other.status_code == 200

            # 跨主体尝试退订或续期 bot-a 的订阅必须失败，且不破坏 bot-a 原订阅
            r_steal_unsub = await _post_modern_mcp(
                mcp_app,
                "events/unsubscribe",
                {"subscriptionId": sub_a_id},
                bearer_token=tok_b,
            )
            assert r_steal_unsub.status_code == 400
            assert r_steal_unsub.json()["error"]["data"]["code"] == "SUBSCRIPTION_NOT_FOUND"

            # 触发 bot-a 私有设备语音消息 + 物理审批完整流程
            core.voice_inbox.push_message(
                bot_id="bot-a",
                node_id="node-priv-a",
                session_id="s-a",
                turn_id="t-a",
                task_id="k-a",
                text="仅 bot-a 可见的私密语音",
            )
            script = DeviceResponderScript(approval_decision="approve")
            async with run_virtual_device_responder(core, node_id="node-priv-a", script=script):
                apr_res = await core.mcp_ask_approval(
                    node_id="node-priv-a",
                    bot_id="bot-a",
                    action="email.send",
                    title="发送外部邮件确认",
                    summary="向客户发送报价单",
                    risk_level="high",
                    timeout_seconds=2.0,
                )
                assert apr_res.approved is True

            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)

            # bot-a 精确收到全部 3 类事件；bot-b 与匿名 0 泄露！
            assert len(received_by_url.get("https://bot-a.example/voice", [])) == 1
            prompt_evs = received_by_url.get("https://bot-a.example/approval-prompt", [])
            assert len(prompt_evs) == 1
            # 极高危安全红线：approval_prompt 载荷绝不能泄露 nonce_token
            assert "nonce_token" not in prompt_evs[0]["json"]["data"]
            assert "nonce_token" not in prompt_evs[0]["raw"].decode("utf-8")

            resolved_evs = received_by_url.get("https://bot-a.example/approval-resolved", [])
            assert len(resolved_evs) == 1
            assert resolved_evs[0]["json"]["data"]["decision"] == "approve"
            assert "nonce_token" not in resolved_evs[0]["raw"].decode("utf-8")

            assert received_by_url.get("https://bot-b.example/leak-check", []) == []
            assert received_by_url.get("https://anon.example/leak-check", []) == []

        ledger_text = cfg.audit_ledger_path.read_text(encoding="utf-8")
        assert TEST_WHSEC_A not in ledger_text
        assert TEST_WHSEC_B not in ledger_text
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


# =====================================================================
# 3. 挑战验证、指数退避重试同 webhook-id、410 自动退订、游标重放与 256 KiB 限幅
# =====================================================================


async def test_webhook_challenge_retry_410_gone_cursor_replay_and_payload_bound(
    tmp_path: Path,
) -> None:
    """验证签名挑战握手、5xx 重试复用 webhook-id、410 自动退订、游标补发与 256 KiB 截断。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    attempts_by_url: dict[str, list[dict[str, Any]]] = {}

    def _mock_target(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        raw = bytes(req.content)
        body = json.loads(raw.decode("utf-8"))
        rec = {"headers": dict(req.headers), "raw": raw, "json": body}
        bucket = attempts_by_url.setdefault(url, [])
        bucket.append(rec)

        if body.get("type") == "io.modelcontextprotocol.events.verification":
            assert verify_standard_webhook_signature(
                secret=TEST_WHSEC_A, headers=req.headers, raw_body=raw
            )
            if url.endswith("/bad-challenge"):
                return httpx.Response(200, json={"challenge": "wrong-nonce"})
            return httpx.Response(200, json={"challenge": body["challenge"]})

        if url.endswith("/flaky"):
            # 仅统计正式事件投递次数（排除挑战握手）：前 2 次返回 503，第 3 次返回 200
            event_count = sum(1 for item in bucket if item["json"].get("type") == "event")
            return httpx.Response(503 if event_count < 3 else 200)
        if url.endswith("/gone"):
            return httpx.Response(410)
        return httpx.Response(200)

    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(
            retry_base_delay_s=0.01,
            webhook_max_retries=3,
            history_buffer_size=16,
        ),
        http_transport=httpx.MockTransport(_mock_target),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(core, "esp32-rel-01", active_bot_id="dots-rel")
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        tok = factory.mint_token(subject="rel", bot_id="dots-rel")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 挑战验证失败必须拒建订阅
            r_bad_ch = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.example/bad-challenge",
                        "secret": TEST_WHSEC_A,
                        "verify": True,
                    },
                },
                bearer_token=tok,
            )
            assert r_bad_ch.status_code == 400
            assert r_bad_ch.json()["error"]["data"]["code"] == "WEBHOOK_VERIFICATION_FAILED"
            assert ev_mgr.subscription_count == 0

            # 2. 挑战验证成功 -> 激活订阅，且重试 503 时保持同一 webhook-id
            r_flaky = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.example/flaky",
                        "secret": TEST_WHSEC_A,
                        "verify": True,
                    },
                },
                bearer_token=tok,
            )
            assert r_flaky.status_code == 200, r_flaky.text
            baseline_cursor = r_flaky.json()["result"]["cursor"]

            # 推送一条超大文本事件（> 300 KiB），检验自动限幅 <= 256 KiB 且 3 次重试同 webhook-id
            core.voice_inbox.push_message(
                bot_id="dots-rel",
                node_id="esp32-rel-01",
                session_id="s-r",
                turn_id="t-r1",
                task_id="k-r1",
                text="超长语音内容" * 40000,
            )
            assert await ev_mgr.wait_for_deliveries(timeout_s=5.0)
            flaky_reqs = [
                r
                for r in attempts_by_url["https://dots.example/flaky"]
                if r["json"]["type"] == "event"
            ]
            assert len(flaky_reqs) == 3
            webhook_ids = {
                {k.lower(): v for k, v in r["headers"].items()}["webhook-id"] for r in flaky_reqs
            }
            assert len(webhook_ids) == 1, "重试必须保持相同的 webhook-id 保障接收端幂等去重"
            for r in flaky_reqs:
                assert len(r["raw"]) <= MAX_EVENT_PAYLOAD_BYTES
                assert r["json"]["data"].get("_truncated") is True
                assert verify_standard_webhook_signature(
                    secret=TEST_WHSEC_A, headers=r["headers"], raw_body=r["raw"]
                )

            # 3. 410 Gone 自动清理失效订阅
            r_gone = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.example/gone",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
            )
            assert r_gone.status_code == 200
            assert ev_mgr.subscription_count == 2

            core.voice_inbox.push_message(
                bot_id="dots-rel",
                node_id="esp32-rel-01",
                session_id="s-r",
                turn_id="t-r2",
                task_id="k-r2",
                text="触发 410 自动注销",
            )
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            assert ev_mgr.subscription_count == 1  # /gone 订阅已被自动移除

            # 4. 游标断点重放：用 baseline_cursor 新建订阅，应立即补发错失的 2 条语音事件
            r_replay = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "cursor": baseline_cursor,
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.example/replay",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
            )
            assert r_replay.status_code == 200
            assert r_replay.json()["result"]["truncated"] is False
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            replayed = attempts_by_url.get("https://dots.example/replay", [])
            assert len(replayed) == 2

            # 5. 当历史缓冲溢出后传极旧游标 cur_000000000000 -> truncated=True
            for idx in range(20):
                core.voice_inbox.push_message(
                    bot_id="dots-rel",
                    node_id="esp32-rel-01",
                    session_id="s-r",
                    turn_id=f"t-ov-{idx}",
                    task_id=f"k-ov-{idx}",
                    text=f"溢出事件 {idx}",
                )
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            r_trunc = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "cursor": "cur_000000000000",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://dots.example/trunc",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
            )
            assert r_trunc.status_code == 200
            assert r_trunc.json()["result"]["truncated"] is True
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
    finally:
        await core.shutdown()


# =====================================================================
# 4. OpenAI Dots 配方卡片 + 控制台 Onboarding + /mcp 完整闭环 E2E
# =====================================================================


async def test_openai_dots_mcp_recipe_onboarding_and_full_duplex_e2e(tmp_path: Path) -> None:
    """端到端验证配方创建、一键接入包、MCP 2.0 订阅、硬件语音推送与反调 botbod_speak。"""
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        plugins_dir=ADAPTERS_DIR,
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    app = create_app(cfg, mount_mcp=True, mount_console=True)

    # 先通过控制台同步 API 验证配方市场、创建 openai-dots-mcp Bot 与一键接入包
    with TestClient(app) as sync_client:
        init_r = sync_client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "OpenAI Dots E2E 测试中枢",
                "admin_password": "StrongPassword2026!",
                "network_mode": "lan",
            },
        )
        assert init_r.status_code == 200, init_r.text
        csrf = init_r.json()["csrf_token"]
        hdrs = {"X-BotBod-CSRF": csrf}

        recipes_resp = sync_client.get("/api/console/northbridge/recipes")
        assert recipes_resp.status_code == 200
        recipe_ids = {r["id"] for r in recipes_resp.json()["recipes"]}
        assert "openai-dots-mcp" in recipe_ids

        create_r = sync_client.post(
            "/api/console/bots",
            json={
                "bot_id": "openai-dots-mcp",
                "recipe_id": "openai-dots-mcp",
                "display_name": "OpenAI Dots 桌面伴侣",
                "enabled": True,
                "make_default": True,
                "config": {"client_kind": "openai_dots", "inbox_mode": "mcp_events_webhook"},
            },
            headers=hdrs,
        )
        assert create_r.status_code == 201, create_r.text
        assert create_r.json()["hot_reloaded"] is True

        ob_r = sync_client.post(
            "/api/console/mcp/onboarding",
            json={"target": "openai_dots", "token_mode": "static"},
            headers=hdrs,
        )
        assert ob_r.status_code == 200, ob_r.text
        ob_data = ob_r.json()
        assert ob_data["bot_id"] == "openai-dots-mcp"
        assert ob_data["mcp_url"].endswith("/mcp")
        assert "events/subscribe" in ob_data["config_snippet"]
        assert "X-MCP-Subscription-Id" in ob_data["config_snippet"]
        dots_bearer = ob_data["token"]

    # 重建应用验证冷重启恢复 + 端到端 MCP 2.0 Webhook 推送与反调硬件播报闭环
    app2 = create_app(cfg, mount_mcp=True, mount_console=True)
    dots_webhooks: list[dict[str, Any]] = []

    def _dots_hook(req: httpx.Request) -> httpx.Response:
        dots_webhooks.append(
            {
                "headers": dict(req.headers),
                "raw": bytes(req.content),
                "json": json.loads(req.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"accepted": True})

    # 注入离线模拟 Webhook 传输层（零外网访问）
    app2.state.mcp_events._custom_transport = httpx.MockTransport(_dots_hook)

    async with app2.router.lifespan_context(app2):
        core2 = app2.state.core
        assert "openai-dots-mcp" in core2.router.loaded_plugins

        await core2.register_device(
            DeviceRegistrationInput(
                node_id="esp32-dots-desk",
                display_name="微雪桌面圆屏",
                protocol=DeviceProtocol.BBP_LITE,
                platform="esp32s3",
                device_family="desktop_companion",
                model_id="waveshare-s3-175c",
                firmware_version="0.2.0",
            )
        )

        # 1. OpenAI Dots 通过冷重启恢复的静态 Bearer 令牌连接 /mcp 并订阅 hardware.voice_message
        r_sub = await _post_modern_mcp(
            app2,
            "events/subscribe",
            {
                "name": "hardware.voice_message",
                "arguments": {"node_id": "esp32-dots-desk"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://dots.openai.com/api/mcp/webhook",
                    "secret": TEST_WHSEC_A,
                },
            },
            bearer_token=dots_bearer,
        )
        assert r_sub.status_code == 200, r_sub.text
        sub_id = r_sub.json()["result"]["subscriptionId"]

        # 2. 用户在桌面硬件按侧键说话 -> 路由到 openai-dots-mcp -> 瞬间推送签名 Webhook 给 Dots
        await core2.router.dispatch_turn(
            TurnContext(
                turn_id="dots-turn-1",
                node_id="esp32-dots-desk",
                bot_id="openai-dots-mcp",
                session_id="sess-dots-desk",
                modality=TurnModality.TEXT,
                text="明天上午十点提醒我开产品评审会",
            )
        )
        assert await app2.state.mcp_events.wait_for_deliveries(timeout_s=3.0)
        assert len(dots_webhooks) == 1
        wh = dots_webhooks[0]
        assert verify_standard_webhook_signature(
            secret=TEST_WHSEC_A, headers=wh["headers"], raw_body=wh["raw"]
        )
        assert {k.lower(): v for k, v in wh["headers"].items()}["x-mcp-subscription-id"] == sub_id
        assert wh["json"]["data"]["text"] == "明天上午十点提醒我开产品评审会"

        # 3. OpenAI Dots 被唤醒后，反调 /mcp 2026-07-28 的 botbod_speak 让硬件开口回复
        sub_tts = core2.event_bus.subscribe(node_id="esp32-dots-desk", event_types=("tts_audio",))
        r_speak = await _post_modern_mcp(
            app2,
            "tools/call",
            {
                "name": "botbod_speak",
                "arguments": {
                    "node_id": "esp32-dots-desk",
                    "text": "好的，明天上午十点的产品评审会我已经帮你记好了！",
                },
            },
            bearer_token=dots_bearer,
            rpc_id=9,
        )
        assert r_speak.status_code == 200, r_speak.text
        speak_sc = r_speak.json()["result"]["structuredContent"]
        assert speak_sc["delivered"] is True
        assert speak_sc["node_id"] == "esp32-dots-desk"
        tts_ev = sub_tts.get_nowait()
        assert "产品评审会我已经帮你记好了" in tts_ev.payload["text"]
        sub_tts.close()
        assert time.time() > 0


async def test_device_status_bot_switched_quota_and_dns_rebinding_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 device_status 状态过滤、bot_switched、单主体订阅配额上限与 DNS 重绑定拦截。"""
    from botbod_hub.mcp_server.events import _check_dns_resolves_public

    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    delivered: list[dict[str, Any]] = []
    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(
            retry_base_delay_s=0.01,
            max_subscriptions_per_principal=2,
        ),
        http_transport=httpx.MockTransport(
            lambda req: (
                delivered.append(json.loads(req.content.decode("utf-8"))),
                httpx.Response(200),
            )[1]
        ),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(core, "esp32-extra-01", active_bot_id="bot-alpha")
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        tok = factory.mint_token(subject="extra-u", bot_id="bot-alpha")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 订阅仅关注 offline 状态的 device_status，以及 bot_switched（占用 2/2 配额）
            r_st = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.device_status",
                    "arguments": {"node_id": "esp32-extra-01", "states": ["offline"]},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://extra.example/status",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
                rpc_id=1,
            )
            assert r_st.status_code == 200

            r_sw = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.bot_switched",
                    "arguments": {"node_id": "esp32-extra-01"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://extra.example/switched",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
                rpc_id=2,
            )
            assert r_sw.status_code == 200

            # 2. 超出单主体配额（第 3 条）必须拒绝
            r_over = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://extra.example/overflow",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
                rpc_id=3,
            )
            assert r_over.status_code == 400
            assert r_over.json()["error"]["code"] == -32602

            # 3. 触发 bot_switched 与离线事件，验证精确过滤投递
            from botbod_hub.core.models import HubEvent

            await core.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id="esp32-extra-01",
                    bot_id="bot-alpha",
                    payload={"state": "thinking", "detail": "should_be_filtered_out"},
                )
            )
            await core.event_bus.apublish(
                HubEvent(
                    event_type="bot_switched",
                    node_id="esp32-extra-01",
                    bot_id="bot-alpha",
                    payload={
                        "active_bot_id": "bot-alpha",
                        "previous_bot_id": "grok-bot",
                        "reason": "physical_button",
                    },
                )
            )
            await core.mark_device_offline("esp32-extra-01", reason="power_off")

            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            names_and_states = [
                (item["name"], item["data"].get("state") or item["data"].get("active_bot_id"))
                for item in delivered
            ]
            assert ("hardware.device_status", "thinking") not in names_and_states
            assert ("hardware.bot_switched", "bot-alpha") in names_and_states
            assert ("hardware.device_status", "offline") in names_and_states

        # 4. DNS 重绑定防护：模拟公网域名被解析到内网元数据 IP 169.254.169.254 时必须阻断
        loop = asyncio.get_running_loop()

        async def _fake_rebind_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
            return [(2, 1, 6, "", ("169.254.169.254", 443))]

        monkeypatch.setattr(loop, "getaddrinfo", _fake_rebind_getaddrinfo)
        with pytest.raises(ValueError, match="DNS 重绑定"):
            await _check_dns_resolves_public(
                "https://rebind.attacker.example/hook",
                allow_private_urls=False,
                allowed_hosts=frozenset(),
            )
    finally:
        await core.shutdown()


# =====================================================================
# 5. 深度安全与全双工闭环回归测试（SSRF/重绑定、并发配额、重启游标、Schema 限幅）
# =====================================================================


async def test_ssrf_nonstandard_ipv4_and_dns_rebinding_pin_ip_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证非标准 IPv4 字面量拦截、webhook_id 点号拒收及防重绑定单次解析固定 IP 传输层。"""
    from httpcore._backends.anyio import AnyIOBackend

    from botbod_hub.mcp_server.events import (
        _is_ssrf_blocked_exception,
        _SsrfSafeHttpTransport,
    )

    for obf_url in (
        "https://2130706433/hook",
        "https://0x7f000001/hook",
        "https://127.1/hook",
        "https://0177.0.0.1/hook",
        "https://0177.0000.0000.0001/hook",
        "https://0x7f.0.0.1/hook",
    ):
        with pytest.raises(ValueError, match="SSRF"):
            validate_webhook_url(obf_url)

    # 正常数字开头但具合法 TLD 的公网域名不可被误伤
    assert (
        validate_webhook_url("https://123.dots.openai.example/hook")
        == "https://123.dots.openai.example/hook"
    )

    # webhook_id 含点号或控制字符须被拒收，杜绝签名拼接歧义
    with pytest.raises(ValueError, match="webhook_id"):
        sign_standard_webhook(
            secret=TEST_WHSEC_A,
            webhook_id="msg.injected",
            webhook_timestamp=1765000000,
            raw_body=b"{}",
        )

    # 验证 _SsrfSafeHttpTransport 在 TCP 建连瞬间只解析一次 DNS：
    # 1) 命中私网 IP 直接抛出可识别的 _SsrfBlockedError
    loop = asyncio.get_running_loop()
    dns_calls: list[str] = []

    async def _rebind_private_gai(host: str, port: int, **_kw: Any) -> list[Any]:
        dns_calls.append(host)
        return [(2, 1, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(loop, "getaddrinfo", _rebind_private_gai)
    async with httpx.AsyncClient(
        transport=_SsrfSafeHttpTransport(),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.ConnectError) as exc_info:
            await client.post("https://rebind-meta.evil.example/hook", content=b"{}")
        assert _is_ssrf_blocked_exception(exc_info.value) is True
    assert dns_calls == ["rebind-meta.evil.example"]

    # 2) 命中公网 IP 时，底层 connect_tcp 收到的必为校验固定后的公网 IP 而非域名（零 TOCTOU）
    dns_calls.clear()
    connected_hosts: list[str] = []

    async def _public_gai(host: str, port: int, **_kw: Any) -> list[Any]:
        dns_calls.append(host)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    async def _fake_super_connect_tcp(
        _self: Any,
        host: str,
        port: int,
        **_kw: Any,
    ) -> Any:
        connected_hosts.append(f"{host}:{port}")
        raise OSError("sentinel-stop-after-ip-pin")

    monkeypatch.setattr(loop, "getaddrinfo", _public_gai)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", _fake_super_connect_tcp)
    async with httpx.AsyncClient(
        transport=_SsrfSafeHttpTransport(),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        with pytest.raises(Exception, match="sentinel-stop-after-ip-pin"):
            await client.post("https://dots.openai.example/hook", content=b"{}")
    assert dns_calls == ["dots.openai.example"]
    assert connected_hosts == ["93.184.216.34:443"]


async def test_concurrent_verify_challenge_quota_and_restart_epoch_cursor_truncation(
    tmp_path: Path,
) -> None:
    """验证并发慢挑战严守订阅配额上限，以及重启跨纪元或超前游标诚实返回 truncated=True。"""
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    async def _slow_verify(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body.get("type") == "io.modelcontextprotocol.events.verification":
            await asyncio.sleep(0.08)
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200)

    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(
            retry_base_delay_s=0.01,
            max_subscriptions_per_principal=2,
        ),
        http_transport=httpx.MockTransport(_slow_verify),
    )
    core.mcp_events = ev_mgr

    try:
        await register_virtual_device(core, "esp32-race-01", active_bot_id="dots-race")
        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        tok = factory.mint_token(subject="race-user", bot_id="dots-race")

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 同时并发 6 个带慢挑战验证的订阅，配额上限为 2 -> 严格最多放行 2 条
            resps = await asyncio.gather(
                *[
                    _post_modern_mcp(
                        mcp_app,
                        "events/subscribe",
                        {
                            "name": "hardware.voice_message",
                            "delivery": {
                                "mode": "webhook",
                                "url": f"https://race.example/h/{i}",
                                "secret": TEST_WHSEC_A,
                                "verify": True,
                            },
                        },
                        bearer_token=tok,
                        rpc_id=10 + i,
                    )
                    for i in range(6)
                ]
            )
            ok_resps = [r for r in resps if r.status_code == 200]
            assert len(ok_resps) == 2
            assert ev_mgr.subscription_count == 2
            old_epoch_cursor = ok_resps[0].json()["result"]["cursor"]

            # 退订后腾出配额，测超前序号游标（模拟重启归零后传入旧游标 cur_000000000100）
            for r in ok_resps:
                sid = r.json()["result"]["subscriptionId"]
                await _post_modern_mcp(
                    mcp_app, "events/unsubscribe", {"subscriptionId": sid}, bearer_token=tok
                )

            r_ahead = await _post_modern_mcp(
                mcp_app,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "cursor": "cur_000000000100",
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://race.example/ahead",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
            )
            assert r_ahead.status_code == 200
            assert r_ahead.json()["result"]["truncated"] is True

        # 2. 模拟 Hub 重启后全新 McpEventManager 实例：收到重启前纪元游标必须诚实返回 truncated=True
        await ev_mgr.aclose()
        ev_mgr_restarted = McpEventManager(
            core,
            config=McpEventsConfig(retry_base_delay_s=0.01),
            http_transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
        )
        core.mcp_events = ev_mgr_restarted
        mcp_app2 = create_mcp_app(core, event_manager=ev_mgr_restarted)
        async with mcp_app2.router.lifespan_context(mcp_app2):
            # 即便重启后已产生新事件，跨纪元旧游标依然不得误判为未截断
            core.voice_inbox.push_message(
                bot_id="dots-race",
                node_id="esp32-race-01",
                session_id="s-r",
                turn_id="t-r",
                task_id="k-r",
                text="重启后的新事件",
            )
            r_cross_epoch = await _post_modern_mcp(
                mcp_app2,
                "events/subscribe",
                {
                    "name": "hardware.voice_message",
                    "cursor": old_epoch_cursor,
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://race.example/after-restart",
                        "secret": TEST_WHSEC_A,
                    },
                },
                bearer_token=tok,
            )
            assert r_cross_epoch.status_code == 200
            assert r_cross_epoch.json()["result"]["truncated"] is True
    finally:
        await core.shutdown()


def test_bounded_payload_truncation_preserves_schema_and_hard_256kib_limit() -> None:
    """验证 256 KiB 限幅按预算优雅裁剪、保留必填键、严格通过 payloadSchema 且绝不越界。"""
    from jsonschema import Draft202012Validator

    from botbod_hub.mcp_server.events import (
        DEFAULT_MCP_EVENT_MAP,
        _serialize_bounded_event_body,
    )

    # 1. 超长语音文本：按剩余字节预算优雅裁剪并严格符合 payloadSchema
    raw_voice = _serialize_bounded_event_body(
        event_id="evt_voice_big",
        subscription_id="sub_1",
        name="hardware.voice_message",
        timestamp="2026-12-09T00:00:00Z",
        cursor="cur_abcd1234_000000000001",
        data={
            "message_id": "m1",
            "node_id": "node-1",
            "bot_id": "openai-dots-mcp",
            "session_id": "s1",
            "turn_id": "t1",
            "task_id": "k1",
            "text": "甲" * 120000,
            "created_at_ms": 1765000000000,
        },
    )
    assert len(raw_voice) <= MAX_EVENT_PAYLOAD_BYTES
    voice_data = json.loads(raw_voice.decode("utf-8"))["data"]
    assert voice_data["_truncated"] is True
    assert len(voice_data["text"].encode("utf-8")) > 200 * 1024
    voice_validator = Draft202012Validator(
        DEFAULT_MCP_EVENT_MAP["hardware.voice_message"].payload_schema
    )
    assert list(voice_validator.iter_errors(voice_data)) == []

    # 2. 超大 options 列表：保留 action/title/risk_level 必填字段并通过 payloadSchema
    raw_apr = _serialize_bounded_event_body(
        event_id="evt_apr_big",
        subscription_id="sub_1",
        name="hardware.approval_prompt",
        timestamp="2026-12-09T00:00:00Z",
        cursor="cur_abcd1234_000000000002",
        data={
            "approval_id": "apr_1",
            "interaction_id": "int_1",
            "node_id": "node-1",
            "bot_id": "openai-dots-mcp",
            "action": "email.send",
            "title": "确认发送外部邮件",
            "summary": "包含大量候选收件人",
            "risk_level": "high",
            "options": ["选项内容" * 300] * 1000,
        },
    )
    assert len(raw_apr) <= MAX_EVENT_PAYLOAD_BYTES
    apr_data = json.loads(raw_apr.decode("utf-8"))["data"]
    assert apr_data["_truncated"] is True
    apr_validator = Draft202012Validator(
        DEFAULT_MCP_EVENT_MAP["hardware.approval_prompt"].payload_schema
    )
    assert list(apr_validator.iter_errors(apr_data)) == []

    # 3. 极端 300 KiB 标识字段兜底：最终字节数必须依然严格 <= 256 KiB
    raw_extreme = _serialize_bounded_event_body(
        event_id="evt_extreme",
        subscription_id="sub_1",
        name="hardware.device_status",
        timestamp="2026-12-09T00:00:00Z",
        cursor="cur_abcd1234_000000000003",
        data={"node_id": "n" * 300000, "state": "idle", "ts_ms": 1765000000000},
    )
    assert len(raw_extreme) <= MAX_EVENT_PAYLOAD_BYTES
    st_data = json.loads(raw_extreme.decode("utf-8"))["data"]
    assert st_data["_truncated"] is True
    st_validator = Draft202012Validator(
        DEFAULT_MCP_EVENT_MAP["hardware.device_status"].payload_schema
    )
    assert list(st_validator.iter_errors(st_data)) == []


async def test_full_duplex_submit_turn_botbod_speak_closes_inbox_and_offline_approval_resolved(
    tmp_path: Path,
) -> None:
    """验证 submit_turn -> voice_message -> botbod_speak 闭环完结不重播及离线审批终态事件。"""
    from botbod_hub.core.models import OutboundEvent, TurnRequest
    from botbod_hub.northbridge.drivers.mcp_bidirectional import McpBidirectionalDriver

    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    # 显式开启自动朗读，验证 botbod_speak 完结信箱时绝不会引发二次重复播报
    core.media.config = core.media.config.model_copy(update={"auto_tts_on_bot_reply": True})

    delivered: list[dict[str, Any]] = []
    ev_mgr = McpEventManager(
        core,
        config=McpEventsConfig(retry_base_delay_s=0.01),
        http_transport=httpx.MockTransport(
            lambda req: (
                delivered.append(json.loads(req.content.decode("utf-8"))),
                httpx.Response(200),
            )[1]
        ),
    )
    core.mcp_events = ev_mgr

    try:
        drv = McpBidirectionalDriver(
            bot_id="openai-dots-mcp",
            inbox=core.voice_inbox,
            config={"client_kind": "openai_dots", "inbox_mode": "mcp_events_webhook"},
        )
        core.router.register_adapter("openai-dots-mcp", drv, make_default=True)
        await core.router.subscribe_all_events(core._on_adapter_outbound_event)
        await register_virtual_device(core, "esp32-duplex-01", active_bot_id="openai-dots-mcp")

        mcp_app = create_mcp_app(core, event_manager=ev_mgr)
        tok = factory.mint_token(subject="dots-duplex", bot_id="openai-dots-mcp")

        async with mcp_app.router.lifespan_context(mcp_app):
            for ev_name, url in (
                ("hardware.voice_message", "https://dots.example/voice"),
                ("hardware.approval_resolved", "https://dots.example/apr-res"),
            ):
                r_sub = await _post_modern_mcp(
                    mcp_app,
                    "events/subscribe",
                    {
                        "name": ev_name,
                        "delivery": {"mode": "webhook", "url": url, "secret": TEST_WHSEC_A},
                    },
                    bearer_token=tok,
                )
                assert r_sub.status_code == 200

            sub_bus = core.event_bus.subscribe(
                node_id="esp32-duplex-01",
                event_types=("tts_audio", "text_delta", "task_done"),
            )
            turn_ack = await core.submit_turn(
                TurnRequest(
                    turn_id="duplex-turn-1",
                    node_id="esp32-duplex-01",
                    bot_id="openai-dots-mcp",
                    modality=TurnModality.TEXT,
                    text="帮我查一下今天日程",
                )
            )
            assert turn_ack.accepted is True
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            assert any(item["name"] == "hardware.voice_message" for item in delivered)

            # OpenAI Dots 通过标准 /mcp 工具 botbod_speak 回复
            r_speak = await _post_modern_mcp(
                mcp_app,
                "tools/call",
                {
                    "name": "botbod_speak",
                    "arguments": {
                        "node_id": "esp32-duplex-01",
                        "text": "你今天下午三点有一场设计评审。",
                    },
                },
                bearer_token=tok,
                rpc_id=20,
            )
            assert r_speak.status_code == 200, r_speak.text
            speak_sc = r_speak.json()["result"]["structuredContent"]
            # 严格保持 5 键冻结契约
            assert set(speak_sc.keys()) == {
                "delivered",
                "node_id",
                "applied_volume_pct",
                "duration_ms_est",
                "audit_entry_hash",
            }
            await asyncio.sleep(0.05)

            # 验证语音信箱已闭环、驱动任务已完结，且仅播报唯一一次 TTS
            assert core.voice_inbox.list_messages(bot_id="openai-dots-mcp", unread_only=True) == []
            all_msgs = core.voice_inbox.list_messages(bot_id="openai-dots-mcp", unread_only=False)
            assert len(all_msgs) == 1
            assert all_msgs[0]["replied"] is True
            assert drv._tasks[turn_ack.task_id]["status"] == "completed"

            bus_events: list[str] = []
            while True:
                try:
                    bus_events.append(sub_bus.get_nowait().event_type)
                except asyncio.QueueEmpty:
                    break
            sub_bus.close()
            assert bus_events.count("tts_audio") == 1
            assert "text_delta" in bus_events
            assert "task_done" in bus_events

            # 验证适配器主动发起审批后若设备离线故障闭锁，仍会触发 hardware.approval_resolved
            delivered.clear()
            await core._on_adapter_outbound_event(
                OutboundEvent.approval_prompt(
                    bot_id="openai-dots-mcp",
                    session_id="sess-apr-offline",
                    approval_id="apr-offline-closure-1",
                    interaction_id="int-offline-closure-1",
                    action="file.delete",
                    title="删除过期缓存",
                    summary="设备断线闭锁测试",
                    risk_level="high",
                    node_id="esp32-duplex-01",
                )
            )
            await core.mark_device_offline("esp32-duplex-01", reason="network_drop")
            assert await ev_mgr.wait_for_deliveries(timeout_s=3.0)
            resolved_evs = [
                item for item in delivered if item["name"] == "hardware.approval_resolved"
            ]
            assert len(resolved_evs) == 1
            assert resolved_evs[0]["data"]["approval_id"] == "apr-offline-closure-1"
            assert resolved_evs[0]["data"]["decision"] == "cancelled"
            assert resolved_evs[0]["data"]["source"] == "timeout_fail_closed"
    finally:
        await core.shutdown()


async def test_mcp_event_subscriptions_persistence_0600_restart_recovery_and_redaction(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验证 MCP 2.0 订阅原子落盘、0700/0600 权限、日志零泄密、冷重启恢复投递与过期/退订同步。"""
    import logging
    import os
    import stat

    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()

    persist_path = tmp_path / "secrets" / "mcp_event_subscriptions.json"
    delivered_after_restart: list[dict[str, Any]] = []

    def _capture_handler(req: httpx.Request) -> httpx.Response:
        delivered_after_restart.append(
            {
                "url": str(req.url),
                "headers": dict(req.headers),
                "raw_body": bytes(req.content),
                "json": json.loads(req.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"ok": True})

    ev_mgr1 = McpEventManager(
        core,
        config=McpEventsConfig(retry_base_delay_s=0.01),
        http_transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
        persistence_path=persist_path,
    )
    core.mcp_events = ev_mgr1

    try:
        await register_virtual_device(
            core,
            "esp32-persist-01",
            allowed_bots=("openai-dots-mcp",),
            active_bot_id="openai-dots-mcp",
        )
        mcp_app1 = create_mcp_app(core, event_manager=ev_mgr1)
        dots_token = factory.mint_token(subject="dots-persist", bot_id="openai-dots-mcp")

        with caplog.at_level(logging.DEBUG, logger="botbod_hub.mcp_server.events"):
            async with mcp_app1.router.lifespan_context(mcp_app1):
                r_sub = await _post_modern_mcp(
                    mcp_app1,
                    "events/subscribe",
                    {
                        "name": "hardware.voice_message",
                        "arguments": {"node_id": "esp32-persist-01"},
                        "delivery": {
                            "mode": "webhook",
                            "url": "https://dots.persist.example/v1/mcp/events",
                            "secret": TEST_WHSEC_A,
                        },
                        "ttlMs": 600_000,
                    },
                    bearer_token=dots_token,
                    rpc_id=101,
                )
                assert r_sub.status_code == 200, r_sub.text
                sub_id = r_sub.json()["result"]["subscriptionId"]

            # 1. 校验持久化文件已原子落盘且权限严格为目录 0700、文件 0600
            assert persist_path.is_file()
            assert stat.S_IMODE(os.stat(persist_path.parent).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(persist_path).st_mode) == 0o600
            saved_data = json.loads(persist_path.read_text(encoding="utf-8"))
            assert len(saved_data["subscriptions"]) == 1
            assert saved_data["subscriptions"][0]["subscription_id"] == sub_id

            # 2. 日志与脱敏摘要绝不含 whsec_ 密钥明文
            assert TEST_WHSEC_A not in caplog.text
            assert TEST_WHSEC_A not in json.dumps(ev_mgr1.list_subscriptions_summary())

            # 3. 混入 1 条已过期订阅和 1 条损坏条目，验证重启恢复跳过异常项并保留有效订阅
            saved_data["subscriptions"].append(
                {
                    "subscription_id": "sub_expired_001",
                    "event_name": "hardware.voice_message",
                    "arguments": {},
                    "url": "https://dots.persist.example/expired",
                    "secret": TEST_WHSEC_B,
                    "principal_key": "bot=openai-dots-mcp|sub=dots-persist|cid=test",
                    "bot_id": "openai-dots-mcp",
                    "created_at_ms": int(time.time() * 1000) - 200_000,
                    "expires_at_ms": int(time.time() * 1000) - 10_000,
                    "refresh_before_ms": int(time.time() * 1000) - 20_000,
                }
            )
            saved_data["subscriptions"].append({"subscription_id": "sub_corrupted", "url": "bad"})
            persist_path.write_text(json.dumps(saved_data), encoding="utf-8")

            # 优雅关闭旧管理器不得抹除持久化文件
            await ev_mgr1.aclose()
            assert persist_path.is_file()

            # 4. 模拟中枢重启后构造全新 McpEventManager：自动加载有效订阅并清理过期/损坏项
            ev_mgr2 = McpEventManager(
                core,
                config=McpEventsConfig(retry_base_delay_s=0.01),
                http_transport=httpx.MockTransport(_capture_handler),
                persistence_path=persist_path,
            )
            core.mcp_events = ev_mgr2
            assert ev_mgr2.subscription_count == 1
            assert ev_mgr2.has_active_subscription(bot_id="openai-dots-mcp") is True
            cleaned_disk = json.loads(persist_path.read_text(encoding="utf-8"))
            assert [item["subscription_id"] for item in cleaned_disk["subscriptions"]] == [sub_id]

            # 5. 重启后硬件说话直接投递到恢复的 Dots Webhook，且签名有效
            core.voice_inbox.push_message(
                bot_id="openai-dots-mcp",
                node_id="esp32-persist-01",
                session_id="sess-after-restart",
                turn_id="turn-after-restart",
                task_id="task-after-restart",
                text="中枢重启后你还能收到我说话吗",
            )
            assert await ev_mgr2.wait_for_deliveries(timeout_s=3.0)
            assert len(delivered_after_restart) == 1
            hit = delivered_after_restart[0]
            assert hit["url"] == "https://dots.persist.example/v1/mcp/events"
            hdrs_lower = {k.lower(): v for k, v in hit["headers"].items()}
            assert hdrs_lower["x-mcp-subscription-id"] == sub_id
            assert verify_standard_webhook_signature(
                secret=TEST_WHSEC_A,
                headers=hit["headers"],
                raw_body=hit["raw_body"],
            )

            # 6. 退订后落盘清空，再次重启不会复活
            mcp_app2 = create_mcp_app(core, event_manager=ev_mgr2)
            async with mcp_app2.router.lifespan_context(mcp_app2):
                r_unsub = await _post_modern_mcp(
                    mcp_app2,
                    "events/unsubscribe",
                    {"subscriptionId": sub_id},
                    bearer_token=dots_token,
                    rpc_id=102,
                )
                assert r_unsub.status_code == 200
            assert ev_mgr2.subscription_count == 0
            after_unsub_disk = json.loads(persist_path.read_text(encoding="utf-8"))
            assert after_unsub_disk["subscriptions"] == []

            await ev_mgr2.aclose()
            ev_mgr3 = McpEventManager(core, persistence_path=persist_path)
            core.mcp_events = ev_mgr3
            assert ev_mgr3.subscription_count == 0
            assert TEST_WHSEC_A not in caplog.text
            assert TEST_WHSEC_B not in caplog.text

        # 7. 验证默认构造纯内存不写盘，且 create_app 自动绑定 secrets 下的订阅持久化路径
        mem_mgr = McpEventManager(core)
        assert mem_mgr.persistence_path is None
        await mem_mgr.aclose()

        app_dir = tmp_path / "full_app"
        app_cfg = HubConfig(
            http_host="127.0.0.1",
            http_port=8080,
            mcp_port=8081,
            db_path=app_dir / "db" / "botbod.sqlite3",
            audit_ledger_path=app_dir / "audit" / "ledger.jsonl",
            plugins_dir=ADAPTERS_DIR,
            media_stub_mode="enabled",
        )
        boot_cfg, _ = apply_auto_bootstrap(app_cfg, auto_bootstrap=True)
        full_app = create_app(boot_cfg, mount_mcp=True, mount_console=False)
        expected_persist = (app_dir / "secrets" / "mcp_event_subscriptions.json").resolve()
        assert full_app.state.mcp_events.persistence_path is not None
        assert full_app.state.mcp_events.persistence_path.resolve() == expected_persist
        await full_app.state.core.shutdown()
    finally:
        await core.shutdown()

