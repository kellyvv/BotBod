"""F16 远端物理 MCP 服务与 OAuth 2.1 中间件黑盒端到端测试套件（第 1 层 5 条 + 第 2 层 8 条）。

验证通道：标准 mcp==2.3.0 Streamable HTTP 客户端 + 原始 HTTP POST /mcp + OAuth 2.1 测试 JWT。
严格对齐 spec_alignment.md D3/D4/D12 与 spec/mcp-physical/v1/tools.json & error.schema.json：
- 分离验证 HTTP 401（过期/伪造签名/缺认证头）vs HTTP 403（只读 Scope 越权写工具）；
- 分离验证 HTTP 400（截断 JSON-RPC -32700）vs HTTP 404（未知 Mcp-Session-Id）；
- botbod_ask_approval 必填参数：action, title, summary, risk_level, timeout_seconds；
- 校验 14 项冻结安全拒绝错误码集合。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
import websockets

from tests.e2e.drivers.bbp_lite_client import (
    AutonomousProvisioningClient,
    BBPLiteClient,
    BBPReceivedMessage,
)
from tests.e2e.drivers.hub_harness import HubProcessHarness
from tests.e2e.drivers.mcp_client import (
    MCP_ERROR_CODES,
    MCP_TOOL_NAMES,
    MCPPhysicalClient,
    OAuthTestTokenFactory,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAMPLE_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


async def _mint_device_token(hub: HubProcessHarness, node_id: str) -> str:
    """经 HTTP 配网接口为设备动态签发合法访问令牌。"""
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        node_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair = mint.extract_token_pair()
    assert pair is not None
    return str(pair["access_token"])


async def _spawn_mcp_hub(
    hub_factory: Callable[..., Any],
    tok_factory: OAuthTestTokenFactory,
    *,
    camera_authorized_nodes: tuple[str, ...] = (),
    approval_timeout_s: float = 2.0,
) -> HubProcessHarness:
    return await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        oauth_shared_secret=tok_factory.verification_key,
        camera_authorized_nodes=camera_authorized_nodes,
        approval_timeout_s=approval_timeout_s,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
    )


async def _register_mcp_device(
    hub: HubProcessHarness,
    node_id: str,
    *,
    camera: bool = False,
    sensors: bool = True,
) -> BBPLiteClient:
    token = await _mint_device_token(hub, node_id)
    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=token,
    )
    await bbp.connect()
    await bbp.send_device_manifest(
        node_id=node_id,
        active_bot_id="grok-bot",
        camera=camera,
        sensors=sensors,
        screen={"has_screen": True, "shape": "rect", "width": 320, "height": 240, "touch": True},
        extra_payload={"supported_sensors": ["temperature_c", "ambient_lux"]},
    )
    with contextlib.suppress(TimeoutError, json.JSONDecodeError):
        await bbp.collect_messages(duration=0.25, max_count=4)
    return bbp


async def _device_responder(
    bbp: BBPLiteClient,
    observed: list[dict[str, Any]],
    *,
    approval_decision: str = "approve",
) -> None:
    while True:
        try:
            msg: BBPReceivedMessage = await bbp.recv_message(timeout=1.0, strict_audio=False)
        except TimeoutError:
            continue
        except (websockets.exceptions.ConnectionClosed, asyncio.CancelledError):
            break

        if msg.kind != "json" or msg.envelope is None:
            continue

        env = msg.envelope
        observed.append(env)
        msg_type = env.get("type")
        payload = env.get("payload") or {}

        if msg_type == "device.invoke":
            invoke_id = str(payload.get("invoke_id", ""))
            command = str(payload.get("command", ""))
            if "snapshot" in command or "camera" in command:
                await bbp.send_device_result(
                    invoke_id,
                    ok=True,
                    payload={
                        "captured": True,
                        "mime_type": "image/jpeg",
                        "image_base64": base64.b64encode(_SAMPLE_JPEG_BYTES).decode("ascii"),
                        "byte_length": len(_SAMPLE_JPEG_BYTES),
                        "image_sha256": hashlib.sha256(_SAMPLE_JPEG_BYTES).hexdigest(),
                        "led_indicator_lit": True,
                    },
                )
            elif "sensor" in command:
                await bbp.send_device_result(
                    invoke_id,
                    ok=True,
                    payload={
                        "readings": {
                            "temperature_c": {"value": 23.8, "unit": "C", "status": "ok"},
                            "ambient_lux": {"value": 310, "unit": "lux", "status": "ok"},
                        }
                    },
                )
            else:
                await bbp.send_device_result(invoke_id, ok=True, payload={"delivered": True})

        elif msg_type == "approval.request":
            await bbp.send_approval_decision(
                approval_id=str(payload["approval_id"]),
                interaction_id=str(payload["interaction_id"]),
                nonce_token=str(payload["nonce_token"]),
                decision=approval_decision,
                source="touch_screen",
            )


def _initialize_jsonrpc_body() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "botbod-e2e-probe", "version": "1.0.0"},
        },
    }


# =====================================================================
# 第 1 层：单特性等价类基础覆盖（5 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f16_l1_01_oauth21_handshake_and_list_tools(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L1-01：携带合法 OAuth 2.1 令牌执行 initialize 与 tools/list，返回 6 个物理工具。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)

    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
    async with mcp.session() as sess:
        assert sess.init_result is not None
        tools = await sess.list_tools()

    names = {t.name for t in tools}
    assert names == set(MCP_TOOL_NAMES), f"工具列表应精确为 6 个冻结物理工具: {names}"
    assert len(MCP_ERROR_CODES) == 14


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f16_l1_02_readonly_tools_list_devices_and_read_sensors(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L1-02：调用 botbod_list_devices 与 botbod_read_sensors 返回脱敏设备与传感器读数。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    node_id = "f16-l1-node-02"
    observed: list[dict[str, Any]] = []

    async with await _register_mcp_device(hub, node_id, sensors=True) as bbp:
        task = asyncio.create_task(_device_responder(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
            async with mcp.session() as sess:
                list_out = await sess.list_devices()
                assert list_out.is_error is False and list_out.data is not None
                assert any(d["node_id"] == node_id for d in list_out.data["devices"])

                sensor_out = await sess.read_sensors(node_id, sensor_names=["temperature_c"])
                assert sensor_out.is_error is False and sensor_out.data is not None
                assert sensor_out.data["node_id"] == node_id
                assert "temperature_c" in sensor_out.data["readings"]
                assert _SHA256_HEX_RE.match(sensor_out.data["audit_entry_hash"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f16_l1_03_output_tools_speak_and_show_card(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L1-03：调用 botbod_speak 与 botbod_show_card 返回成功，硬件实时收到对应帧。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    node_id = "f16-l1-node-03"
    observed: list[dict[str, Any]] = []

    async with await _register_mcp_device(hub, node_id) as bbp:
        task = asyncio.create_task(_device_responder(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                spk_out = await sess.speak("MCP 语音播报联调", node_id=node_id, urgency="normal")
                card_out = await sess.show_card(
                    "发布通知",
                    "构建完成，等待查看",
                    node_id=node_id,
                    urgency="high",
                    actions=[{"action_id": "ok", "label": "确认"}],
                )
            assert spk_out.is_error is False and spk_out.data is not None
            assert spk_out.data["delivered"] is True
            assert _SHA256_HEX_RE.match(spk_out.data["audit_entry_hash"])

            assert card_out.is_error is False and card_out.data is not None
            assert card_out.data["displayed"] is True
            assert _SHA256_HEX_RE.match(card_out.data["audit_entry_hash"])

            await asyncio.sleep(0.2)
            assert any(e.get("type") == "ui.card" for e in observed), (
                f"硬件端应收到 ui.card 控制帧: {observed}"
            )
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f16_l1_04_ask_approval_blocks_until_device_approves(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L1-04：调用 botbod_ask_approval 阻塞等待设备同意并返回一致授权结果。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory, approval_timeout_s=3.0)
    node_id = "f16-l1-node-04"
    observed: list[dict[str, Any]] = []

    async with await _register_mcp_device(hub, node_id) as bbp:
        task = asyncio.create_task(_device_responder(bbp, observed, approval_decision="approve"))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.ask_approval(
                    node_id=node_id,
                    action="merge_pr",
                    title="确认合并变更",
                    summary="将分支代码合入主干",
                    risk_level="high",
                    timeout_seconds=10,
                )
            assert out.is_error is False and out.data is not None
            assert out.data["approved"] is True
            assert out.data["decision"] == "approve"
            assert out.data["fail_closed"] is False
            assert out.data["source"] == "touch_screen"
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
            req = next(e for e in observed if e.get("type") == "approval.request")
            assert req["payload"]["approval_id"] == out.data["approval_id"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f16_l1_05_capture_snapshot_with_camera_authorized(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L1-05：设备相机授权开启下调用 botbod_capture_snapshot 下发拍照并回传图像结果。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    node_id = "f16-l1-cam-05"
    hub = await _spawn_mcp_hub(
        hub_factory, tok_factory, camera_authorized_nodes=(node_id,)
    )
    observed: list[dict[str, Any]] = []

    async with await _register_mcp_device(hub, node_id, camera=True) as bbp:
        task = asyncio.create_task(_device_responder(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.capture_snapshot(node_id, reason="扫描桌面白板")
            assert out.is_error is False and out.data is not None
            assert out.data["captured"] is True
            assert out.data["led_indicator_lit"] is True
            assert out.data["mime_type"] in {"image/jpeg", "image/webp"}
            assert len(out.data["image_base64"]) >= 4
            assert _SHA256_HEX_RE.match(out.data["image_sha256"])
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# =====================================================================
# 第 2 层：边界、极值与非法拒绝验证（8 条，严格分离 401/403 与 400/404）
# =====================================================================


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_01_forged_jwt_returns_401(hub_factory: Callable[..., Any]) -> None:
    """TC-F16-L2-01：携带篡改签名 JWT 访问 /mcp 返回 HTTP 401 且带 WWW-Authenticate 挑战头。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url)

    resp = await mcp.raw_post_mcp(
        _initialize_jsonrpc_body(),
        bearer_token=tok_factory.mint_forged_token(),
    )
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_02_expired_jwt_returns_401(hub_factory: Callable[..., Any]) -> None:
    """TC-F16-L2-02：携带已过期 JWT 访问 /mcp 调用 botbod_ask_approval 精确返回 HTTP 401。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url)

    resp = await mcp.raw_post_mcp(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "botbod_ask_approval",
                "arguments": {
                    "action": "test_expired",
                    "title": "过期令牌测试",
                    "summary": "应返回 401 而非 403",
                    "risk_level": "high",
                },
            },
        },
        bearer_token=tok_factory.mint_expired_token(),
    )
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_03_unknown_tool_name_rejected(hub_factory: Callable[..., Any]) -> None:
    """TC-F16-L2-03：tools/call 请求未注册未知工具 botbod_delete_system 返回标准错误且服务稳健。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())

    async with mcp.session() as sess:
        out = await sess.call_tool("botbod_delete_system", {"force": True})
        assert out.is_error is True
        # 验证同一会话仍可正常调用合法只读工具
        list_out = await sess.list_devices()
        assert list_out.is_error is False


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_04_invalid_schema_missing_title_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L2-04：tools/call 调用 botbod_show_card 缺失必填 title 字段返回 isError 响应。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())

    async with mcp.session() as sess:
        out = await sess.call_tool("botbod_show_card", {"body": "缺失标题字段"})
        assert out.is_error is True
        assert "title" in out.raw_text.lower()


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_05_malformed_jsonrpc_returns_400_parse_error(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L2-05：向 /mcp 发送截断损坏 JSON 文本返回 HTTP 400 且 JSON-RPC 错误码 -32700。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())

    resp = await mcp.raw_post_mcp(b'{"jsonrpc":"2.0","id":1,"method":')
    assert resp.status_code == 400
    assert isinstance(resp.json_data, dict)
    assert resp.json_data.get("error", {}).get("code") == -32700


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_06_readonly_scope_returns_403_no_device_prompt(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L2-06：仅含 physical:read 的有效令牌调用 botbod_ask_approval 返 HTTP 403 且无弹窗。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    node_id = "f16-l2-node-06"
    ro_token = tok_factory.mint_readonly_token()

    async with await _register_mcp_device(hub, node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=ro_token)
        # 先使用合法 initialize 取得有效 Mcp-Session-Id，避免与 404 会话缺失混淆
        init_resp = await mcp.raw_post_mcp(_initialize_jsonrpc_body(), bearer_token=ro_token)
        assert init_resp.status_code == 200
        session_id = init_resp.headers.get("mcp-session-id")

        call_resp = await mcp.raw_post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "botbod_ask_approval",
                    "arguments": {
                        "node_id": node_id,
                        "action": "unauthorized_write",
                        "title": "只读作用域越权",
                        "summary": "只读令牌不得触发物理审批",
                        "risk_level": "high",
                    },
                },
            },
            bearer_token=ro_token,
            session_id=session_id,
        )
        assert call_resp.status_code == 403, (
            f"只读 Scope 越权调用高危写工具应返回 HTTP 403，实际: {call_resp.status_code}"
        )
        msgs = await bbp.collect_messages(duration=0.4, max_count=8)
        assert not any(
            m.kind == "json" and m.envelope and m.envelope.get("type") == "approval.request"
            for m in msgs
        )


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_07_invalid_mcp_session_id_returns_404(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L2-07：跳过 initialize 携带无效 Mcp-Session-Id 发起 tools/call 返回 HTTP 404。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())

    resp = await mcp.raw_post_mcp(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "botbod_list_devices", "arguments": {}},
        },
        session_id="invalid-unknown-mcp-session-404",
    )
    assert resp.status_code == 404


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f16_l2_08_missing_auth_header_returns_401(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F16-L2-08：未携带 Authorization Bearer 头访问 /mcp 返回 HTTP 401 且带挑战头。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_mcp_hub(hub_factory, tok_factory)
    mcp = MCPPhysicalClient(hub.mcp_url)

    resp = await mcp.raw_post_mcp(_initialize_jsonrpc_body(), include_auth=False)
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers
