"""F10 安全策略引擎与按键门控黑盒端到端测试套件（第 1 层 5 条 + 第 2 层 6 条）。

验证通道：隔离中枢进程 + 标准 MCP Streamable HTTP 客户端 + 轻量 BBP-Lite/1.0 WSS 客户端。
严格遵循黑盒原则，不导入任何被测私有模块。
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
from tests.e2e.drivers.hub_harness import HubProcessHarness, run_audit_verify
from tests.e2e.drivers.mcp_client import (
    MCP_ERROR_CODES,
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


async def _spawn_policy_hub(
    hub_factory: Callable[..., Any],
    tok_factory: OAuthTestTokenFactory,
    *,
    dnd_enabled: bool = False,
    camera_authorized_nodes: tuple[str, ...] = (),
    approval_timeout_s: float = 1.0,
) -> HubProcessHarness:
    return await hub_factory(
        dnd_enabled=dnd_enabled,
        camera_authorized_nodes=camera_authorized_nodes,
        approval_timeout_s=approval_timeout_s,
        oauth_public_key=tok_factory.verification_key,
        oauth_shared_secret=tok_factory.verification_key,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "openai-dots"),
    )


async def _register_bbp_device(
    hub: HubProcessHarness,
    *,
    node_id: str,
    active_bot_id: str = "grok-bot",
    camera: bool = False,
    sensors: bool = True,
    extra_payload: dict[str, Any] | None = None,
) -> BBPLiteClient:
    token = await _mint_device_token(hub, node_id)
    client = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=token,
    )
    await client.connect()
    merged_extra: dict[str, Any] = {
        "supported_sensors": ["temperature_c", "ambient_lux"],
    }
    if extra_payload:
        merged_extra.update(extra_payload)
    await client.send_device_manifest(
        node_id=node_id,
        active_bot_id=active_bot_id,
        camera=camera,
        sensors=sensors,
        extra_payload=merged_extra,
    )
    # 等待网关回传注册确认或短暂让出事件循环确保注册落盘
    with contextlib.suppress(TimeoutError, json.JSONDecodeError):
        await client.collect_messages(duration=0.25, max_count=4)
    return client


async def _device_responder_loop(
    client: BBPLiteClient,
    observed: list[dict[str, Any]],
    *,
    auto_approve: bool = True,
) -> None:
    """后台响应 device.invoke 与 approval.request，并记录收到的全部控制信封。"""
    while True:
        try:
            msg: BBPReceivedMessage = await client.recv_message(timeout=1.0, strict_audio=False)
        except TimeoutError:
            continue
        except (websockets.exceptions.ConnectionClosed, asyncio.CancelledError):
            break

        if msg.kind == "audio":
            observed.append(
                {
                    "type": "tts_audio",
                    "bytes": len(msg.raw_bytes or b""),
                }
            )
            continue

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
                img_b64 = base64.b64encode(_SAMPLE_JPEG_BYTES).decode("ascii")
                await client.send_device_result(
                    invoke_id,
                    ok=True,
                    payload={
                        "captured": True,
                        "mime_type": "image/jpeg",
                        "image_base64": img_b64,
                        "byte_length": len(_SAMPLE_JPEG_BYTES),
                        "image_sha256": hashlib.sha256(_SAMPLE_JPEG_BYTES).hexdigest(),
                        "led_indicator_lit": True,
                    },
                )
            elif "sensor" in command:
                await client.send_device_result(
                    invoke_id,
                    ok=True,
                    payload={
                        "readings": {
                            "temperature_c": {"value": 24.5, "unit": "C", "status": "ok"},
                        }
                    },
                )
            else:
                await client.send_device_result(invoke_id, ok=True, payload={"delivered": True})

        elif msg_type == "approval.request" and auto_approve:
            await client.send_approval_decision(
                approval_id=str(payload["approval_id"]),
                interaction_id=str(payload["interaction_id"]),
                nonce_token=str(payload["nonce_token"]),
                decision="approve",
                source="physical_button",
            )


# =====================================================================
# 第 1 层：单特性等价类基础覆盖（5 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f10_l1_01_speak_allowed_without_open_mic(hub_factory: Callable[..., Any]) -> None:
    """TC-F10-L1-01：非 DND 时段、作用域内设备调用 botbod_speak 放行且无开麦指令。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, dnd_enabled=False)

    node_id = "f10-l1-node-01"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.speak(
                    "下午三点准时评审",
                    node_id=node_id,
                    urgency="normal",
                    volume_pct=65,
                )
            assert out.is_error is False, f"正常播报不应被拒绝: {out.raw_text}"
            assert out.data is not None
            assert out.data["delivered"] is True
            assert out.data["node_id"] == node_id
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
            # 确认设备端未收到任何开麦控制指令
            for env in observed:
                raw_dump = json.dumps(env, ensure_ascii=False).lower()
                assert "open_mic" not in raw_dump
                assert "listen_after" not in raw_dump
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f10_l1_02_scoped_readonly_sensors_allowed(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L1-02：Bot A 携带合法权限读取授权给 Bot A 的设备传感器应放行并返回读数。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory)

    node_id = "f10-l1-node-02"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(
        hub, node_id=node_id, active_bot_id="grok-bot", sensors=True
    ) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            token = tok_factory.mint_readonly_token(bot_id="grok-bot")
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=token)
            async with mcp.session() as sess:
                out = await sess.read_sensors(node_id, sensor_names=["temperature_c"])
            assert out.is_error is False, f"合法只读传感器查询失败: {out.raw_text}"
            assert out.data is not None
            assert out.data["node_id"] == node_id
            assert "temperature_c" in out.data["readings"]
            assert out.data["readings"]["temperature_c"]["status"] in {"ok", "stale", "unavailable"}
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f10_l1_03_camera_snapshot_allowed_with_led_lit(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L1-03：设备相机授权开启后调用 botbod_capture_snapshot 放行并强制亮指示灯。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    node_id = "f10-l1-cam-03"
    hub = await _spawn_policy_hub(
        hub_factory,
        tok_factory,
        camera_authorized_nodes=(node_id,),
    )

    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id, camera=True) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.capture_snapshot(node_id, reason="识别桌面器件")
            assert out.is_error is False, f"授权相机拍照不应被拒绝: {out.raw_text}"
            assert out.data is not None
            assert out.data["captured"] is True
            assert out.data["led_indicator_lit"] is True
            assert out.data["mime_type"] in {"image/jpeg", "image/webp"}
            assert _SHA256_HEX_RE.match(out.data["image_sha256"])
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f10_l1_04_dnd_critical_speak_exempted(hub_factory: Callable[..., Any]) -> None:
    """TC-F10-L1-04：全天 DND 启用下以最高紧急级别 critical 调用 botbod_speak 豁免放行。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, dnd_enabled=True)

    node_id = "f10-l1-node-04"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.speak(
                    "紧急机房温度过高告警",
                    node_id=node_id,
                    urgency="critical",
                )
            assert out.is_error is False, f"critical 级别在 DND 下应当豁免: {out.raw_text}"
            assert out.data is not None
            assert out.data["delivered"] is True
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
            deadline = asyncio.get_running_loop().time() + 1.0
            while not observed and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert observed, "设备端应当收到紧急播报指令"
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier1
@pytest.mark.security_mcp
async def test_tc_f10_l1_05_fresh_interaction_id_first_consumption_allowed(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L1-05：携带全新 UUID interaction_id 提交物理按键确认应策略放行并推进状态。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, approval_timeout_s=3.0)

    node_id = "f10-l1-node-05"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed, auto_approve=True))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.ask_approval(
                    node_id=node_id,
                    action="send_weekly_report",
                    title="确认发送周报",
                    summary="将向团队发送本周进度总结",
                    risk_level="medium",
                    timeout_seconds=10,
                )
            assert out.is_error is False, f"首次全新 interaction_id 审批失败: {out.raw_text}"
            assert out.data is not None
            assert out.data["approved"] is True
            assert out.data["decision"] == "approve"
            assert out.data["fail_closed"] is False
            assert _SHA256_HEX_RE.match(out.data["audit_entry_hash"])
            req_envs = [e for e in observed if e.get("type") == "approval.request"]
            assert len(req_envs) == 1
            assert req_envs[0]["payload"]["interaction_id"] == out.data["interaction_id"]
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


# =====================================================================
# 第 2 层：边界、极值与非法拒绝验证（6 条）
# =====================================================================


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_01_dnd_blocks_normal_speak(hub_factory: Callable[..., Any]) -> None:
    """TC-F10-L2-01：DND 生效期间以 normal 紧急度调用 botbod_speak 应返回 DND_ACTIVE 拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, dnd_enabled=True)

    node_id = "f10-l2-node-01"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.speak("普通提醒消息", node_id=node_id, urgency="normal")
            assert out.is_error is True
            assert out.error is not None
            assert out.error.code == "DND_ACTIVE"
            assert out.error.fail_closed is True
            await asyncio.sleep(0.15)
            assert not observed, "DND 拦截后设备不得收到任何播报或执行帧"
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_02_cross_bot_scope_denied(hub_factory: Callable[..., Any]) -> None:
    """TC-F10-L2-02：Bot B 凭据操作仅授权给 Bot A 的设备返回 POLICY_BLOCKED 或 FORBIDDEN_SCOPE。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory)

    node_id = "f10-l2-node-02"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(
        hub,
        node_id=node_id,
        active_bot_id="grok-bot",
        extra_payload={"allowed_bots": ["grok-bot"]},
    ) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            bot_b_token = tok_factory.mint_token(bot_id="openai-dots")
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=bot_b_token)
            # 先建立合法 MCP 会话取得 Mcp-Session-Id，避免触发 404 会话缺失
            init_resp = await mcp.raw_post_mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "botbod-e2e-probe", "version": "1.0.0"},
                    },
                },
                bearer_token=bot_b_token,
            )
            assert init_resp.status_code == 200
            session_id = init_resp.headers.get("mcp-session-id")
            assert session_id

            call_resp = await mcp.raw_post_mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "botbod_speak",
                        "arguments": {
                            "node_id": node_id,
                            "text": "越权跨 Bot 播报",
                            "urgency": "normal",
                        },
                    },
                },
                bearer_token=bot_b_token,
                session_id=session_id,
            )
            assert call_resp.status_code == 403
            assert "www-authenticate" in call_resp.headers
            assert isinstance(call_resp.json_data, dict)
            err_code = call_resp.json_data.get("code")
            assert err_code in {"POLICY_BLOCKED", "FORBIDDEN_SCOPE"}
            assert err_code in MCP_ERROR_CODES
            assert call_resp.json_data.get("fail_closed") is True
            assert "POLICY_DENIED" in str(call_resp.json_data.get("message", ""))
            audit_hash = call_resp.json_data.get("audit_entry_hash")
            assert isinstance(audit_hash, str) and _SHA256_HEX_RE.match(audit_hash)
            await asyncio.sleep(0.15)
            assert not observed, "跨 Bot 越权调用不得向设备下发任何指令"
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_03_camera_disabled_blocks_snapshot(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L2-03：相机授权关闭下调用 botbod_capture_snapshot 应返回 CAMERA_DISABLED。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, camera_authorized_nodes=())

    node_id = "f10-l2-cam-03"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id, camera=True) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.capture_snapshot(node_id, reason="未授权静默拍照试探")
            assert out.is_error is True
            assert out.error is not None
            assert out.error.code == "CAMERA_DISABLED"
            assert out.error.fail_closed is True
            await asyncio.sleep(0.15)
            assert not observed, "相机未授权时设备不得收到任何拍照指令"
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_04_replayed_interaction_id_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L2-04：再次提交已被消费的 interaction_id 应被重放防护拦截拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory, approval_timeout_s=3.0)

    node_id = "f10-l2-node-04"
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            approval_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="transfer_confirm",
                    title="一次性确认",
                    summary="验证防重放令牌",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_payload = req_env["payload"]
            await bbp.send_approval_decision(
                approval_id=req_payload["approval_id"],
                interaction_id=req_payload["interaction_id"],
                nonce_token=req_payload["nonce_token"],
                decision="approve",
                source="physical_button",
            )
            first_out = await approval_task
            assert first_out.is_error is False
            assert first_out.data is not None
            assert first_out.data["approved"] is True

            # 尝试重放已被消费的 interaction_id 与 nonce_token
            await bbp.send_approval_decision(
                approval_id=req_payload["approval_id"],
                interaction_id=req_payload["interaction_id"],
                nonce_token=req_payload["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            replies = await bbp.collect_messages(duration=0.6, max_count=8)
            err_texts = " ".join(
                json.dumps(m.envelope, ensure_ascii=False)
                for m in replies
                if m.kind == "json" and m.envelope is not None
            )
            assert any(
                marker in err_texts
                for marker in ("REPLAY_DETECTED", "APPROVAL_ALREADY_RESOLVED", "error", "rejected")
            ), f"重放相同 interaction_id 应当收到明确拒绝反馈，实际: {replies}"


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_05_remote_silent_open_mic_absolutely_blocked(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L2-05：企图通过 botbod_speak 夹带静默开麦参数应被绝对拦截并落盘审计。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory)

    node_id = "f10-l2-node-05"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
            async with mcp.session() as sess:
                out = await sess.speak(
                    "正常文本",
                    node_id=node_id,
                    extra_args={"open_mic": True},
                )
            assert out.is_error is True, "夹带 open_mic=True 必须绝对拒绝"
            if out.error is not None:
                assert out.error.code in {
                    "MIC_REMOTE_ACTIVATION_FORBIDDEN",
                    "POLICY_BLOCKED",
                }
                assert out.error.fail_closed is True
            assert not observed, "静默开麦拦截后设备端不得收到任何执行指令"
            assert hub.is_running is True
            # 确认审计账本仍然保持可验证连续状态（若已有写入）
            if hub.paths.audit_ledger_path.is_file() and hub.read_ledger_entries():
                verify_res = run_audit_verify(
                    hub.paths.audit_ledger_path, db_path=hub.paths.db_path
                )
                assert verify_res.returncode == 0
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)


@pytest.mark.tier2
@pytest.mark.security_mcp
async def test_tc_f10_l2_06_unsupported_sensor_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F10-L2-06：查询未在设备能力中声明的越界传感器应返回 SENSOR_UNSUPPORTED。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_policy_hub(hub_factory, tok_factory)

    node_id = "f10-l2-node-06"
    observed: list[dict[str, Any]] = []
    async with await _register_bbp_device(hub, node_id=node_id, sensors=True) as bbp:
        responder = asyncio.create_task(_device_responder_loop(bbp, observed))
        try:
            mcp = MCPPhysicalClient(
                hub.mcp_url, bearer_token=tok_factory.mint_readonly_token(bot_id="grok-bot")
            )
            async with mcp.session() as sess:
                out = await sess.read_sensors(
                    node_id, sensor_names=["unsupported_geiger_counter"]
                )
            assert out.is_error is True
            assert out.error is not None
            assert out.error.code == "SENSOR_UNSUPPORTED"
            assert out.error.fail_closed is True
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)
