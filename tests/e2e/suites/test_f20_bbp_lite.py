"""F20（BBP-Lite/1.0 WSS 网关）第 1/2 层黑盒测试套件。

覆盖用例清单（共 10 条）：
- F20 第 1 层（5 条）：TC-F20-L1-01 至 TC-F20-L1-05
- F20 第 2 层（5 条）：TC-F20-L2-01 至 TC-F20-L2-05
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
import websockets
from websockets.exceptions import InvalidStatus

from tests.e2e.drivers.bbp_lite_client import (
    BBP_MAX_AUDIO_PAYLOAD,
    TERMINAL_STATES,
    AutonomousProvisioningClient,
    BBPLiteClient,
    pack_audio_frame,
)
from tests.e2e.drivers.mcp_client import MCPPhysicalClient, OAuthTestTokenFactory
from tests.e2e.stubs.media_stubs import synthesize_pcm16


async def _mint_device_token(hub: Any, node_id: str) -> str:
    """经 HTTP 配网接口为 BBP-Lite 设备签发访问令牌。"""
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        node_id,
        bearer_token=hub.config.provisioning_hmac_secret,
    )
    assert mint.status_code == 200
    pair = mint.extract_token_pair()
    assert pair is not None
    return str(pair["access_token"])


def _extract_ws_reject_status(exc: BaseException) -> int | None:
    resp = getattr(exc, "response", None)
    if resp is not None and hasattr(resp, "status_code"):
        return int(resp.status_code)
    if hasattr(exc, "status_code"):
        return int(exc.status_code)  # type: ignore[attr-defined]
    return None


# ==============================================================================
# F20 第 1 层：BBP-Lite/1.0 WSS 网关基础测试（5 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f20_l1_01_bbp_lite_device_manifest_register(hub_factory: Any) -> None:
    """TC-F20-L1-01：直连 /ws/bbp-lite/v1 发送 device.manifest 注册并在 MCP 查询可见在线。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(oauth_shared_secret=tok_factory.verification_key)
    dev_token = await _mint_device_token(hub, "bbp-f20-01")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-01", token=dev_token) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-f20-01",
            guide="# 4G 随身工牌\n支持语音回合与物理审批。",
        )
        # 检查状态同步确认或独立经 MCP 查询设备在线
        msgs = await bbp.collect_messages(duration=0.4)
        for item in msgs:
            if item.kind == "json" and item.envelope and item.envelope.get("type") == "ui.state":
                assert item.envelope["payload"]["state"] in TERMINAL_STATES

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            res = await sess.list_devices(include_guide=True)
            assert not res.is_error
            devices = (res.data or {}).get("devices", [])
            matched = [d for d in devices if d.get("node_id") == "bbp-f20-01"]
            assert matched, f"注册表中未发现 bbp-f20-01: {devices}"
            assert matched[0].get("online") is True


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f20_l1_02_bbp_lite_text_turn_flow(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F20-L1-02：发送纯文本 turn.start/turn.text/turn.end，按序收小写状态与卡片回复。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    dev_token = await _mint_device_token(hub, "bbp-f20-02")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-02", token=dev_token) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f20-02")
        await bbp.start_turn("turn-f20-02", modality="text")
        await bbp.send_turn_text("turn-f20-02", "总结今天的工作事项")
        await bbp.end_turn("turn-f20-02", reason="complete", total_audio_frames=0)

        # 等待中枢向 grok_stub 完成出站派发，再由云端桩回推签名卡片与终态事件
        deadline = asyncio.get_running_loop().time() + 3.0
        while not grok_stub.received_requests and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert len(grok_stub.received_requests) >= 1
        outbound_req = grok_stub.received_requests[-1]["json"]
        task_id = str(outbound_req["task_id"])
        session_id = str(outbound_req["session_id"])

        cb_resp = await grok_stub.send_inbound_webhook(
            f"{hub.http_base_url}/adapters/grok-bot/webhook",
            {
                "events": [
                    {
                        "event_type": "text_delta",
                        "task_id": task_id,
                        "session_id": session_id,
                        "node_id": "bbp-f20-02",
                        "text": "今天完成了协议对齐与端到端闭环。",
                        "final": True,
                    },
                    {
                        "event_type": "assistant_card",
                        "task_id": task_id,
                        "session_id": session_id,
                        "node_id": "bbp-f20-02",
                        "title": "今日工作总结",
                        "body": "已完成既定任务并保持全链路可观测。",
                    },
                    {
                        "event_type": "task_done",
                        "task_id": task_id,
                        "session_id": session_id,
                        "node_id": "bbp-f20-02",
                        "final_state": "completed",
                        "summary_text": "今天完成了协议对齐与端到端闭环。",
                    },
                ]
            },
        )
        assert cb_resp.status_code == 200

        collected = await bbp.collect_messages(duration=2.5, max_count=32)
        envelopes = [m.envelope for m in collected if m.kind == "json" and m.envelope]
        types = [e.get("type") for e in envelopes]
        assert any(t in {"turn.ack", "ui.state", "turn.done", "ui.card"} for t in types), types
        for env in envelopes:
            if env.get("type") in {"turn.ack", "ui.state"} and "state" in env.get("payload", {}):
                assert env["payload"]["state"] in TERMINAL_STATES
        assert any(t in {"turn.done", "ui.card"} for t in types), f"缺少终态或卡片回复: {types}"


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f20_l1_03_bbp_lite_binary_audio_and_tts_downlink(
    hub_factory: Any,
    grok_stub: Any,
    media_stub: Any,
) -> None:
    """TC-F20-L1-03：上行 16 字节大端二进制音频帧经 STT 桩转写，触发适配器并回传 TTS/卡片。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "media": {
                "stt_url": f"{media_stub.base_url}/stt/transcribe",
                "tts_url": f"{media_stub.base_url}/tts/synthesize",
            },
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            },
        },
        extra_env={
            "BOTBOD_STT_URL": f"{media_stub.base_url}/stt/transcribe",
            "BOTBOD_TTS_URL": f"{media_stub.base_url}/tts/synthesize",
        },
    )
    grok_stub.configure_mcp_hook(
        mcp_url=hub.mcp_url,
        bearer_token=tok_factory.mint_token(bot_id="grok-bot"),
        actions=[
            {
                "name": "botbod_speak",
                "arguments": {
                    "node_id": "bbp-f20-03",
                    "text": "语音播报下行测试完成。",
                    "urgency": "normal",
                },
            }
        ],
    )
    dev_token = await _mint_device_token(hub, "bbp-f20-03")
    pcm = synthesize_pcm16(duration_ms=40, sample_rate=16000, freq_hz=440.0)

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-03", token=dev_token) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-f20-03",
            codecs=("pcm16le", "opus", "lc3"),
            sample_rates=(16000,),
        )
        await bbp.start_turn(
            "turn-f20-03",
            modality="voice",
            codec="pcm16le",
            sample_rate=16000,
        )
        await bbp.send_audio_frame(
            pcm,
            codec="pcm16le",
            sample_rate_hz=16000,
            frame_ms=40,
            seq=0,
            timestamp_ms=0,
            end_of_stream=True,
        )
        await bbp.end_turn("turn-f20-03", total_audio_frames=1)

        # 等待中枢向 grok_stub 完成出站派发后，回推签名回复事件与终态
        deadline = asyncio.get_running_loop().time() + 3.0
        while not grok_stub.received_requests and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert len(grok_stub.received_requests) >= 1
        outbound_req = grok_stub.received_requests[-1]["json"]
        task_id = str(outbound_req["task_id"])
        session_id = str(outbound_req["session_id"])

        cb_resp = await grok_stub.send_inbound_webhook(
            f"{hub.http_base_url}/adapters/grok-bot/webhook",
            {
                "events": [
                    {
                        "event_type": "text_delta",
                        "task_id": task_id,
                        "session_id": session_id,
                        "node_id": "bbp-f20-03",
                        "text": "语音播报下行测试完成。",
                        "final": True,
                    },
                    {
                        "event_type": "task_done",
                        "task_id": task_id,
                        "session_id": session_id,
                        "node_id": "bbp-f20-03",
                        "final_state": "completed",
                        "summary_text": "语音播报下行测试完成。",
                    },
                ]
            },
        )
        assert cb_resp.status_code == 200

        collected = await bbp.collect_messages(duration=3.0, max_count=64)
        has_downlink_audio = any(m.kind == "audio" for m in collected)
        has_downlink_card_or_done = any(
            m.kind == "json"
            and m.envelope is not None
            and m.envelope.get("type") in {"ui.card", "turn.done", "turn.delta"}
            for m in collected
        )
        assert has_downlink_audio or has_downlink_card_or_done
        assert len(grok_stub.received_requests) >= 1


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f20_l1_04_bbp_lite_bot_switch_and_approval_deny_flow(
    hub_factory: Any,
    grok_stub: Any,
    coze_stub: Any,
) -> None:
    """TC-F20-L1-04：bot.switch 切换并响应 approval.request 回传 deny/nonce_token 完成闭环。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "coze"),
        oauth_shared_secret=tok_factory.verification_key,
        adapter_endpoints={
            "grok-bot": grok_stub.webhook_url,
            "coze": coze_stub.base_url,
        },
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                },
            }
        },
    )
    dev_token = await _mint_device_token(hub, "bbp-f20-04")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-04", token=dev_token) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f20-04")
        await bbp.switch_bot("coze")
        switch_res = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert switch_res["payload"]["direction"] == "result"
        assert switch_res["payload"]["ok"] is True
        assert switch_res["payload"]["active_bot_id"] == "coze"

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            ask_task = asyncio.create_task(
                sess.ask_approval(
                    node_id="bbp-f20-04",
                    action="transfer_file",
                    title="外发文件审批",
                    summary="确认拒绝或放行本次外发文件操作",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            assert len(req_p["nonce_token"]) >= 32

            # D2/D9 校准：使用 deny 枚举与 touch_screen 来源
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="deny",
                source="touch_screen",
            )
            outcome = await ask_task
            assert outcome.is_error or (
                outcome.data is not None and outcome.data.get("decision") == "deny"
            )
            if outcome.error is not None:
                assert outcome.error.code == "APPROVAL_REJECTED"


@pytest.mark.tier1
@pytest.mark.gateways
async def test_tc_f20_l1_05_bbp_lite_device_invoke_and_result(hub_factory: Any) -> None:
    """TC-F20-L1-05：中枢下发 device.invoke 至 BBP-Lite 终端，设备回传 device.result。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        camera_authorized_nodes=("bbp-f20-05",),
    )
    dev_token = await _mint_device_token(hub, "bbp-f20-05")

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-05", token=dev_token) as bbp:
        await bbp.send_device_manifest(
            node_id="bbp-f20-05",
            camera=True,
            sensors=True,
        )
        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            sensor_task = asyncio.create_task(sess.read_sensors("bbp-f20-05"))
            try:
                invoke_env = await bbp.wait_for_type("device.invoke", timeout=5.0)
                invoke_id = invoke_env["payload"]["invoke_id"]
                await bbp.send_device_result(
                    invoke_id,
                    ok=True,
                    payload={"temperature_c": 24.5, "battery_pct": 88},
                )
                outcome = await sensor_task
            except BaseException:
                sensor_task.cancel()
                await asyncio.gather(sensor_task, return_exceptions=True)
                raise
            assert not outcome.is_error
            assert outcome.data is not None
            assert "24.5" in json.dumps(outcome.data, ensure_ascii=False)


# ==============================================================================
# F20 第 2 层：BBP-Lite/1.0 边界、极值与非法拒绝测试（5 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f20_l2_01_bbp_lite_turn_before_manifest_rejected(hub_factory: Any) -> None:
    """TC-F20-L2-01：跳过 device.manifest 直接发送 turn.start 返回未注册错误并拒绝路由。"""
    hub = await hub_factory()
    dev_token = await _mint_device_token(hub, "bbp-f20-l2-01")

    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bbp-f20-l2-01", token=dev_token
    ) as bbp:
        await bbp.start_turn("turn-unreg-01", modality="text")
        msg = await bbp.recv_message(timeout=5.0)
        assert msg.kind == "json" and msg.envelope is not None
        raw_text = json.dumps(msg.envelope, ensure_ascii=False)
        assert "error" in raw_text.lower() or msg.envelope.get("payload", {}).get("ok") is False


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f20_l2_02_bbp_lite_malformed_json_isolated(hub_factory: Any) -> None:
    """TC-F20-L2-02：发送畸形 JSON 文本返回 INVALID_JSON，并发连接正常无扰。"""
    hub = await hub_factory()
    tok_bad = await _mint_device_token(hub, "bbp-f20-l2-02-bad")
    tok_ok = await _mint_device_token(hub, "bbp-f20-l2-02-ok")

    async with (
        BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-l2-02-bad", token=tok_bad) as bad_cli,
        BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-l2-02-ok", token=tok_ok) as ok_cli,
    ):
        await ok_cli.send_device_manifest(node_id="bbp-f20-l2-02-ok")
        await bad_cli.send_raw_text("{bad json")
        err_msg = await bad_cli.recv_message(timeout=5.0)
        assert err_msg.kind == "json" and err_msg.envelope is not None
        assert "INVALID_JSON" in json.dumps(err_msg.envelope)

        # 验证并发正常连接完全不受影响
        await ok_cli.start_turn("turn-ok-concurrent", modality="text")
        await ok_cli.send_turn_text("turn-ok-concurrent", "并发正常消息")
        await ok_cli.end_turn("turn-ok-concurrent", reason="complete", total_audio_frames=0)
        ack = await ok_cli.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f20_l2_03_bbp_lite_missing_auth_rejected_401(hub_factory: Any) -> None:
    """TC-F20-L2-03：缺失 Authorization 凭据连接 /ws/bbp-lite/v1 在握手阶段返回 401。"""
    hub = await hub_factory()
    bbp = BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-no-auth", token=None)

    with pytest.raises((InvalidStatus, websockets.exceptions.WebSocketException)) as exc_info:
        await bbp.connect()

    assert _extract_ws_reject_status(exc_info.value) == 401


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f20_l2_04_bbp_lite_empty_and_oversize_binary_frame_rejected(
    hub_factory: Any,
) -> None:
    """TC-F20-L2-04：0 字节空二进制帧与超过 16384 B 载荷的二进制帧均被拒绝并下发错误帧。"""
    hub = await hub_factory()
    dev_token = await _mint_device_token(hub, "bbp-f20-l2-04")

    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bbp-f20-l2-04", token=dev_token
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-f20-l2-04")

        # 1. 空二进制帧
        await bbp.send_raw_bytes(b"")
        err1 = await bbp.recv_message(timeout=5.0)
        assert err1.kind == "json" and err1.envelope is not None
        assert "error" in json.dumps(err1.envelope).lower()

        # 2. 超限载荷二进制帧（16385 B > BBP_MAX_AUDIO_PAYLOAD）
        oversize_frame = pack_audio_frame(
            b"\x01" * (BBP_MAX_AUDIO_PAYLOAD + 1),
            codec="opus",
            override_payload_len=BBP_MAX_AUDIO_PAYLOAD + 1,
        )
        await bbp.send_raw_bytes(oversize_frame)
        err2 = await bbp.recv_message(timeout=5.0)
        assert err2.kind == "json" and err2.envelope is not None
        assert "error" in json.dumps(err2.envelope).lower()


@pytest.mark.tier2
@pytest.mark.gateways
async def test_tc_f20_l2_05_bbp_lite_abrupt_disconnect_cleanup_and_reconnect(
    hub_factory: Any,
    grok_stub: Any,
) -> None:
    """TC-F20-L2-05：对话中途强制断连后用同 node_id 重连，旧任务清理干净且立即可用。"""
    hub = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
        adapter_endpoints={"grok-bot": grok_stub.webhook_url},
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                }
            }
        },
    )
    dev_token = await _mint_device_token(hub, "bbp-f20-l2-05")

    cli1 = BBPLiteClient(hub.bbp_lite_ws_url, node_id="bbp-f20-l2-05", token=dev_token)
    await cli1.connect()
    await cli1.send_device_manifest(node_id="bbp-f20-l2-05")
    await cli1.start_turn("turn-abrupt-1", modality="text")
    # 未发送 turn.end 即突然断连
    await cli1.close()

    await asyncio.sleep(0.15)
    async with BBPLiteClient(
        hub.bbp_lite_ws_url, node_id="bbp-f20-l2-05", token=dev_token
    ) as cli2:
        await cli2.send_device_manifest(node_id="bbp-f20-l2-05")
        await cli2.start_turn("turn-reconnect-2", modality="text")
        await cli2.send_turn_text("turn-reconnect-2", "重连后立即发送的新任务")
        await cli2.end_turn("turn-reconnect-2", reason="complete", total_audio_frames=0)
        ack = await cli2.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["turn_id"] == "turn-reconnect-2"
        assert ack["payload"]["accepted"] is True
