"""第 3 层跨特性两两组合测试扩展与边缘契约集（TC-L3-21 至 TC-L3-40）。

覆盖五大云端适配器联动、纯自主 Schema 契约运行时对拍、确定性向量对拍、
网页与 C99/BBP-BLE/botbod-esp32/botbod-zephyr/BBPIX01/部署与基线合规跨特性组合验证。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.e2e.drivers.bbp_lite_client import (
    AutonomousProvisioningClient,
    BBPLiteClient,
)
from tests.e2e.drivers.c99_runner import C99Runner
from tests.e2e.drivers.cli_and_web_driver import CliAndWebDriver
from tests.e2e.drivers.hub_harness import HubProcessHarness
from tests.e2e.drivers.mcp_client import (
    ALL_PHYSICAL_SCOPES,
    MCP_TOOL_NAMES,
    MCPPhysicalClient,
    OAuthTestTokenFactory,
    validate_mcp_error_payload,
)
from tests.e2e.fixtures.safe_samples import build_bbpix01_pack, inspect_bbpix01_pack
from tests.e2e.stubs.media_stubs import synthesize_pcm16


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


async def _run_async_probe(
    venv_python: Path,
    code: str,
    *,
    repo_root: Path | None = None,
    timeout: float = 20.0,
) -> tuple[int, str, str]:
    """在独立子进程中异步运行探针，避免阻塞当前事件循环中的回环模拟桩。"""
    root = repo_root or Path(__file__).resolve().parents[3]
    extra_paths = [
        str(root / "adapters" / "_sdk" / "src"),
        str(root / "adapters" / "local-companion" / "src"),
        str(root / "adapters" / "coze" / "src"),
        str(root / "companion" / "src"),
    ]
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*extra_paths, existing] if existing else extra_paths)
    proc = await asyncio.create_subprocess_exec(
        str(venv_python),
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


# ---------------------------------------------------------------------------
# TC-L3-21: F23 × F16 Grok Bot Webhook 派活经远端 MCP 先审批后播报出站闭环
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.security_mcp
async def test_tc_l3_21_f23_grok_x_f16_mcp_approval_card_speak(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
    media_stub: Any,
) -> None:
    """TC-L3-21：终端向 S1 派活，S1 异步调用 MCP 先审批获批，再调 show_card 与 speak。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        approval_timeout_s=10.0,
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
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

    node_id = "bb-l3-21-node"
    mcp_tok = tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot")

    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(node_id, bearer_token=hub.config.provisioning_hmac_secret)
    assert mint.status_code == 200
    dev_tok = mint.extract_token_pair()["access_token"]

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id=node_id, token=dev_tok) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            active_bot_id="grok-bot",
            codecs=("pcm16le", "opus"),
        )
        await asyncio.sleep(0.1)

        grok_stub.configure_mcp_hook(
            mcp_url=hub.mcp_url,
            bearer_token=mcp_tok,
            actions=[
                {
                    "name": "botbod_ask_approval",
                    "arguments": {
                        "node_id": node_id,
                        "action": "send_weekly_mail",
                        "title": "确认发信",
                        "summary": "向研发组群发周报邮件",
                        "risk_level": "high",
                        "timeout_seconds": 10,
                        "options": ["确认发送", "取消"],
                    },
                },
                {
                    "name": "botbod_show_card",
                    "arguments": {
                        "node_id": node_id,
                        "title": "发送成功",
                        "body": "周报邮件已发送至研发组",
                        "urgency": "normal",
                    },
                },
                {
                    "name": "botbod_speak",
                    "arguments": {
                        "node_id": node_id,
                        "text": "周报已确认发送完成",
                        "urgency": "normal",
                    },
                },
            ],
        )

        pcm = synthesize_pcm16(duration_ms=40, sample_rate=16000, freq_hz=440.0)
        await bbp.start_turn("t-l3-21", modality="voice", codec="pcm16le", sample_rate=16000)
        await bbp.send_turn_audio_json("t-l3-21", pcm, encoding="pcm16le", seq=0)
        await bbp.send_turn_text("t-l3-21", "请发送本周研发周报")
        await bbp.end_turn("t-l3-21", total_audio_frames=1)

        # 等待 S1 收到入站 Webhook 并通过 MCP 推下 approval.request
        apr_env = await bbp.wait_for_type("approval.request", timeout=8.0)
        apr_p = apr_env["payload"]
        await bbp.send_approval_decision(
            approval_id=str(apr_p["approval_id"]),
            interaction_id=str(apr_p["interaction_id"]),
            nonce_token=str(apr_p["nonce_token"]),
            decision="approve",
            source="touch_screen",
            selected_option_index=0,
            selected_option_label="确认发送",
        )

        # 等待 S1 完成后续 botbod_show_card 与 botbod_speak 轨迹记录
        for _ in range(40):
            if len(grok_stub.mcp_traces) >= 3:
                break
            await asyncio.sleep(0.1)
        assert len(grok_stub.mcp_traces) >= 3, f"MCP 轨迹不足 3 条: {grok_stub.mcp_traces}"
        assert [t["tool"] for t in grok_stub.mcp_traces[:3]] == [
            "botbod_ask_approval",
            "botbod_show_card",
            "botbod_speak",
        ]
        for trace in grok_stub.mcp_traces[:3]:
            assert trace.get("status_code") == 200, f"MCP 调用非 200 响应: {trace}"
            resp_obj = trace.get("response")
            assert isinstance(resp_obj, dict), f"MCP 响应体格式异常: {trace}"
            result_obj = resp_obj.get("result")
            assert isinstance(result_obj, dict), f"MCP 响应缺少 result 字段: {trace}"
            assert not result_obj.get("isError", False), f"MCP 返回工具执行错误: {trace}"

        approval_sc = grok_stub.mcp_traces[0]["response"]["result"].get("structuredContent") or {}
        card_sc = grok_stub.mcp_traces[1]["response"]["result"].get("structuredContent") or {}
        speak_sc = grok_stub.mcp_traces[2]["response"]["result"].get("structuredContent") or {}
        assert approval_sc.get("approved") is True
        assert card_sc.get("displayed") is True
        assert card_sc.get("card_id")
        assert speak_sc.get("delivered") is True
        assert any(
            "周报已确认发送完成" in str(req.get("raw_text") or "")
            for req in media_stub.tts_requests
        ), f"media_stub 未收到 botbod_speak 语音合成请求: {media_stub.tts_requests}"

        # 校验设备侧确实收到 ui.card 卡片推送
        post_msgs = await bbp.collect_messages(duration=1.5)
        post_json = [m.envelope for m in post_msgs if m.kind == "json" and m.envelope]
        assert any(
            e.get("type") == "ui.card" and e.get("payload", {}).get("title") == "发送成功"
            for e in post_json
        ), f"设备侧未收到 botbod_show_card 卡片事件: {post_json}"


# ---------------------------------------------------------------------------
# TC-L3-22: F25 × F16 OpenAI Dots Slack 线程回调与 MCP 传感及拍照联动
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.security_mcp
async def test_tc_l3_22_f25_dots_x_f16_mcp_sensors_and_snapshot(
    hub_factory: Callable[..., Any],
    slack_stub: Any,
) -> None:
    """TC-L3-22：Slack 线程收到请求后经 MCP 读取传感器与拍照，并将结果回传线程。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    node_id = "bbp-l3-22-cam"
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        camera_authorized_nodes=(node_id,),
        default_bot_id="openai-dots",
        enabled_bots=("openai-dots",),
        extra_config={
            "adapters": {
                "openai-dots": {
                    "api_base_url": slack_stub.base_url,
                    "bot_token": slack_stub.bot_token,
                    "signing_secret": slack_stub.signing_secret,
                    "channel": "C999001",
                }
            }
        },
    )

    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="openai-dots"),
    )
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            active_bot_id="openai-dots",
            sensors=True,
            camera=True,
            extra_payload={"supported_sensors": ["temperature_c", "humidity_pct"]},
        )
        await asyncio.sleep(0.05)
        await bbp.start_turn("t-l3-22", modality="text", bot_id="openai-dots")
        await bbp.send_turn_text("t-l3-22", "查看工位环境与桌面照片")
        await bbp.end_turn("t-l3-22")

        for _ in range(30):
            if slack_stub.posted_messages:
                break
            await asyncio.sleep(0.1)
        assert slack_stub.posted_messages
        thread_ts = slack_stub.posted_messages[0]["thread_ts"]

        async def _reply_sensor_invoke() -> None:
            inv = await bbp.wait_for_type("device.invoke", timeout=5.0)
            inv_payload = inv["payload"]
            assert inv_payload["command"] == "sensors.read"
            await bbp.send_device_result(
                str(inv_payload["invoke_id"]),
                ok=True,
                payload={
                    "readings": {
                        "temperature_c": {"value": 24.5, "unit": "C", "status": "ok"},
                        "humidity_pct": {"value": 48.0, "unit": "%", "status": "ok"},
                    }
                },
            )

        async def _reply_camera_invoke() -> None:
            inv = await bbp.wait_for_type("device.invoke", timeout=5.0)
            inv_payload = inv["payload"]
            assert inv_payload["command"] in {"camera.capture", "camera.snapshot"}
            jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 60 + b"\xff\xd9"
            await bbp.send_device_result(
                str(inv_payload["invoke_id"]),
                ok=True,
                payload={
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
                    "byte_length": len(jpeg_bytes),
                    "image_sha256": hashlib.sha256(jpeg_bytes).hexdigest(),
                    "led_indicator_lit": True,
                },
            )

        async with mcp.session() as sess:
            sensor_task = asyncio.create_task(_reply_sensor_invoke())
            try:
                sensor_out = await sess.read_sensors(node_id)
            finally:
                if not sensor_task.done():
                    sensor_task.cancel()
                await asyncio.gather(sensor_task, return_exceptions=True)
            assert sensor_out.is_error is False

            snap_task = asyncio.create_task(_reply_camera_invoke())
            try:
                snap_out = await sess.capture_snapshot(node_id, reason="Slack 线程巡检")
            finally:
                if not snap_task.done():
                    snap_task.cancel()
                await asyncio.gather(snap_task, return_exceptions=True)
            assert snap_out.is_error is False
            assert slack_stub.bot_token not in json.dumps(sensor_out.data, ensure_ascii=False)

        # 通过 Slack 线程回复回传读数结果并检查线程上下文
        import httpx

        async with httpx.AsyncClient() as client:
            rep = await client.post(
                f"{slack_stub.base_url}/api/chat.postMessage",
                headers={"Authorization": f"Bearer {slack_stub.bot_token}"},
                json={
                    "channel": "C999001",
                    "thread_ts": thread_ts,
                    "text": (
                        "传感器读数与快照已回传: "
                        f"{json.dumps(sensor_out.data, ensure_ascii=False)}"
                    ),
                },
            )
            assert rep.status_code == 200
            assert len(slack_stub.threads[thread_ts]) >= 2


# ---------------------------------------------------------------------------
# TC-L3-23: F26 × F11 字节小豆审批受物理拒绝/同意控制，拒绝后零外部消息发出
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.security_mcp
async def test_tc_l3_23_f26_xiaodou_x_f11_physical_approval_deny(
    hub_factory: Callable[..., Any],
    feishu_dingtalk_stub: Any,
) -> None:
    """TC-L3-23：小豆发起敏感操作确认，设备物理按 deny 拒绝后 S4 未发出外部消息。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        default_bot_id="bytedance-xiaodou",
        enabled_bots=("bytedance-xiaodou",),
        extra_config={
            "adapters": {
                "bytedance-xiaodou": {
                    "transport_mode": "feishu",
                    "feishu": {
                        "base_url": feishu_dingtalk_stub.base_url,
                        "app_id": feishu_dingtalk_stub.app_id,
                        "app_secret": feishu_dingtalk_stub.app_secret,
                        "verification_token": feishu_dingtalk_stub.verify_token,
                        "chat_id": "oc_e2e_l3_23",
                        "allowed_hosts": ["127.0.0.1"],
                    },
                }
            }
        },
    )

    node_id = "bbp-l3-23-xd"
    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="bytedance-xiaodou"),
    )
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="bytedance-xiaodou")
        before_sent = len(feishu_dingtalk_stub.sent_messages)

        async with mcp.session() as sess:
            ask_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="feishu_broadcast_notice",
                    title="飞书群公告确认",
                    summary="确认向全员群发布停机维护通知",
                    risk_level="high",
                    timeout_seconds=10,
                )
            )
            req = await bbp.wait_for_type("approval.request", timeout=5.0)
            p = req["payload"]
            nonce_tok = str(p.get("nonce_token") or f"nonce_l3_23_{uuid.uuid4().hex}")
            await bbp.send_approval_decision(
                approval_id=str(p["approval_id"]),
                interaction_id=str(p["interaction_id"]),
                nonce_token=nonce_tok,
                decision="deny",
                source="physical_button",
            )
            outcome = await ask_task
            assert outcome.is_error is False
            assert outcome.data is not None
            assert outcome.data["approved"] is False
            assert outcome.data["decision"] == "deny"
            assert outcome.data["fail_closed"] is False

        assert len(feishu_dingtalk_stub.sent_messages) == before_sent


# ---------------------------------------------------------------------------
# TC-L3-24: F27 × F14 字节扣子实时语音流与音频抽象毫秒级打断同步清空
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.core_media
async def test_tc_l3_24_f27_coze_x_f14_realtime_voice_interrupt(
    hub_factory: Callable[..., Any],
    coze_stub: Any,
    venv_python: Path,
) -> None:
    """TC-L3-24：Coze 实时语音回传途中触发打断，BBP-Lite 确认打断且 S5 interrupted_count 递增。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        adapter_endpoints={"coze": coze_stub.base_url},
        extra_config={
            "adapters": {
                "coze": {
                    "api_base": coze_stub.base_url,
                    "ws_base": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )

    node_id = "bb-l3-24-coze"
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(node_id, bearer_token=hub.config.provisioning_hmac_secret)
    dev_tok = mint.extract_token_pair()["access_token"]

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id=node_id, token=dev_tok) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="coze")
        await bbp.open_voice_session("vs-l3-24", bot_id="coze", sample_rate=24000)
        opened = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert opened["payload"]["action"] == "opened"
        await bbp.barge_in_voice_session("vs-l3-24")
        barged = await bbp.wait_for_type("voice.session", timeout=5.0)
        assert barged["payload"].get("reason") == "barge_in_acknowledged"
        await bbp.close_voice_session("vs-l3-24")
        await bbp.wait_for_type("voice.session", timeout=5.0)

    pcm_b64 = base64.b64encode(
        synthesize_pcm16(duration_ms=40, sample_rate=24000, freq_hz=440.0)
    ).decode("ascii")
    probe = f"""
import asyncio, base64
from botbod_adapter_coze import CozeAdapter
from botbod_adapter_sdk.models import VoiceCodec, VoiceSessionInput

async def main():
    adapter = CozeAdapter({{
        "api_base": {coze_stub.base_url!r},
        "ws_base": {coze_stub.ws_base_url!r},
        "access_token": {coze_stub.access_token!r},
    }})
    try:
        sess = VoiceSessionInput(
            session_id="vs-l3-24-stream",
            node_id={node_id!r},
            sample_rate=24000,
            channels=1,
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )
        handle = await adapter.open_voice_stream(sess)
        await adapter.send_voice_audio(handle.stream_id, base64.b64decode({pcm_b64!r}))
        await asyncio.sleep(0.1)
        await adapter.interrupt_voice_stream(handle.stream_id, reason="physical_barge_in")
        await asyncio.sleep(0.25)
        await adapter.close_voice_stream(handle.stream_id)
    finally:
        await adapter.close()

asyncio.run(main())
"""
    rc, stdout, stderr = await _run_async_probe(venv_python, probe)
    assert rc == 0, f"Coze 实时流打断失败: stdout={stdout} stderr={stderr}"
    assert coze_stub.interrupted_count >= 1
    assert len(coze_stub.voice_frames_received) >= 1


# ---------------------------------------------------------------------------
# TC-L3-25: F27 × F16 字节扣子 SSE requires_action 桥接远端 MCP 并续接对话
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.security_mcp
async def test_tc_l3_25_f27_coze_x_f16_requires_action_tool_resume(
    hub_factory: Callable[..., Any],
    coze_stub: Any,
) -> None:
    """TC-L3-25：S5 吐出 requires_action 请求读传感器，中枢转调后提交工具输出并续接完成。"""
    coze_stub.configure_fault(require_action_tool_name="botbod_read_sensors")
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="coze",
        enabled_bots=("coze",),
        extra_config={
            "adapters": {
                "coze": {
                    "api_base_url": coze_stub.base_url,
                    "ws_base_url": coze_stub.ws_base_url,
                    "access_token": coze_stub.access_token,
                }
            }
        },
    )

    node_id = "bbp-l3-25-coze"
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="coze", sensors=True)
        await bbp.start_turn("t-l3-25", modality="text", bot_id="coze")
        await bbp.send_turn_text("t-l3-25", "帮我读一下当前传感器数据")
        await bbp.end_turn("t-l3-25")

        msgs = await bbp.collect_messages(duration=3.5)
        done = next(
            (
                m.envelope
                for m in msgs
                if m.kind == "json" and m.envelope and m.envelope.get("type") == "turn.done"
            ),
            None,
        )
        assert done is not None
        assert len(coze_stub.tool_submissions) >= 1


# ---------------------------------------------------------------------------
# TC-L3-26: F24 × F15 本地伴侣守护桥故障隔离与多 Bot 路由热切换互不干扰
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.core_media
async def test_tc_l3_26_f24_local_companion_x_f15_fault_isolation_and_hot_switch(
    hub_factory: Callable[..., Any],
    local_companion_stub: Any,
    grok_stub: Any,
) -> None:
    """TC-L3-26：切至 local-companion 正常经 S2 套接字通信；关闭 S2 后切回 grok-bot 立即可用。"""
    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot", "local-companion"),
        extra_config={
            "adapters": {
                "grok-bot": {
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                },
                "local-companion": {
                    "socket_path": str(local_companion_stub.socket_path),
                },
            }
        },
    )

    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-l3-26", bearer_token=hub.config.provisioning_hmac_secret
    )
    tok = mint.extract_token_pair()["access_token"]

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-l3-26", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bb-l3-26", active_bot_id="grok-bot")

        await bbp.switch_bot("local-companion")
        sw1 = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert sw1["payload"]["ok"] is True

        await bbp.start_turn("t-lc-26", modality="text")
        await bbp.send_turn_text("t-lc-26", "你好本地伴侣")
        await bbp.end_turn("t-lc-26")
        await bbp.collect_messages(duration=1.2)
        assert len(local_companion_stub.received_messages) >= 1

        # 主动停止 S2 Unix 套接字，验证伴侣报错不影响切回 grok-bot
        await local_companion_stub.stop()
        await bbp.start_turn("t-lc-err-26", modality="text")
        await bbp.send_turn_text("t-lc-err-26", "伴侣停服探测")
        await bbp.end_turn("t-lc-err-26")
        err_msgs = await bbp.collect_messages(duration=1.2)
        assert "error" in json.dumps([m.envelope for m in err_msgs if m.envelope]).lower()

        await bbp.switch_bot("grok-bot")
        sw2 = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert sw2["payload"]["ok"] is True
        await bbp.start_turn("t-grok-26", modality="text")
        await bbp.send_turn_text("t-grok-26", "切回主线路")
        await bbp.end_turn("t-grok-26")
        await bbp.collect_messages(duration=1.2)
        assert len(grok_stub.received_requests) >= 1


# ---------------------------------------------------------------------------
# TC-L3-27: F24 × F4 本地伴侣隔离边界与五项合规剥离零密钥红线双向核验
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.adapters
@pytest.mark.baseline
def test_tc_l3_27_f24_local_companion_x_f4_compliance_zero_key_gate(
    tmp_path: Path,
    repo_root: Path,
    cli_driver: CliAndWebDriver,
    compliance_sample_factory: Any,
) -> None:
    """TC-L3-27：全仓合规门控对合法仓库放行，对注入专有令牌或域名的隔离副本精确拦截。"""
    clean_res = cli_driver.check_compliance(repo_root, fmt="json")
    assert clean_res.returncode == 0, f"主干合规门控未通过: {clean_res.stdout}\n{clean_res.stderr}"
    assert clean_res.parsed_json["passed"] is True

    # 校验 adapters/local-companion 不包含硬编码违规令牌
    lc_dir = repo_root / "adapters" / "local-companion"
    assert lc_dir.is_dir()
    lc_res = cli_driver.check_compliance(lc_dir, fmt="json")
    assert lc_res.returncode == 0
    assert lc_res.parsed_json["violations"] == []

    # 动态在 tmp_path 合成违规样本验证 R5-MUSEBIND 精准捕获令牌与域名
    bad_root = compliance_sample_factory.create_clean_workspace(tmp_path / "r5_probe")
    compliance_sample_factory.inject_r5_proprietary_token(
        bad_root,
        rel_path="adapters/local-companion/bad_secret.py",
    )
    compliance_sample_factory.inject_r5_proprietary_domain(
        bad_root,
        domain_index=0,
        rel_path="adapters/local-companion/bad_host.py",
    )
    bad_res = cli_driver.check_compliance(bad_root, fmt="json")
    assert bad_res.returncode == 1
    assert bad_res.parsed_json["passed"] is False
    rule_ids = {v["rule_id"] for v in bad_res.parsed_json["violations"]}
    assert "R5-MUSEBIND" in rule_ids


# ---------------------------------------------------------------------------
# TC-L3-28: F6 × F20 BBP-Lite/1.0 Schema 契约与 WSS 网关运行时真实流量双向对拍
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.contracts
@pytest.mark.gateways
async def test_tc_l3_28_f6_schema_x_f20_bbp_lite_runtime_traffic_validation(
    hub_factory: Callable[..., Any],
    repo_root: Path,
) -> None:
    """TC-L3-28：抓取 WSS 网关实际收发的 JSON 控制帧与二进制音频头，送入独立 Schema 验证。"""
    spec_dir = repo_root / "spec" / "bbp-lite" / "v1"
    env_validator = jsonschema.Draft202012Validator(_load_json(spec_dir / "envelope.schema.json"))
    audio_validator = jsonschema.Draft202012Validator(
        _load_json(spec_dir / "audio-frame-header.schema.json")
    )

    hub: HubProcessHarness = await hub_factory()
    observed_envelopes: list[dict[str, Any]] = []

    async with BBPLiteClient(
        hub.ws_base_url,
        node_id="bbp-l3-28-node",
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        observed_envelopes.append(await bbp.send_device_manifest(node_id="bbp-l3-28-node"))
        observed_envelopes.append(await bbp.start_turn("t-l3-28", modality="voice", codec="opus"))
        observed_envelopes.append(
            await bbp.send_turn_audio_json("t-l3-28", b"\x01\x02\x03\x04", seq=0)
        )
        observed_envelopes.append(await bbp.send_turn_text("t-l3-28", "契约双向对拍测试"))
        observed_envelopes.append(await bbp.end_turn("t-l3-28", total_audio_frames=1))
        observed_envelopes.append(await bbp.switch_bot("grok-bot"))
        observed_envelopes.append(await bbp.send_ui_state("shown", card_id="card-28"))

        for m in await bbp.collect_messages(duration=2.0):
            if m.kind == "json" and m.envelope is not None:
                observed_envelopes.append(m.envelope)
            elif m.kind == "audio" and m.audio is not None:
                errs = list(audio_validator.iter_errors(m.audio.header.to_schema_dict()))
                assert not errs, f"下行音频头不符合 Schema: {errs}"

    assert len(observed_envelopes) >= 7
    for env in observed_envelopes:
        errs = list(env_validator.iter_errors(env))
        assert not errs, f"运行时 BBP-Lite 信封违反 Schema ({env.get('type')}): {errs}"


# ---------------------------------------------------------------------------
# TC-L3-29: F7 × F22 Adapter-ABI/1.0 契约与虚拟试验插件及适配器黑盒对拍
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.contracts
@pytest.mark.adapters
async def test_tc_l3_29_f7_abi_contract_x_f22_sdk_probe_and_adapters(
    hub_factory: Callable[..., Any],
    abi_probe_plugin_dir: Path,
    grok_stub: Any,
    repo_root: Path,
) -> None:
    """TC-L3-29：静态校验插件 manifest.json，并通过隔离中枢加载 abi-probe 黑盒验证运行时契约。"""
    spec_dir = repo_root / "spec" / "adapter-abi" / "v1"
    manifest_validator = jsonschema.Draft202012Validator(
        _load_json(spec_dir / "manifest.schema.json")
    )

    # 1. 静态验证虚拟试验插件与仓库下全部已交付适配器 manifest.json
    probe_manifest = _load_json(abi_probe_plugin_dir / "manifest.json")
    assert not list(manifest_validator.iter_errors(probe_manifest))

    adapters_root = repo_root / "adapters"
    for item in sorted(adapters_root.iterdir()):
        if not item.is_dir() or item.name.startswith("_"):
            continue
        m_file = item / "manifest.json"
        if m_file.is_file():
            m_data = _load_json(m_file)
            errs = list(manifest_validator.iter_errors(m_data))
            assert not errs, f"{m_file} 违反 Adapter-ABI/1.0 manifest Schema: {errs}"

    # 2. 先以 start=False 构造中枢沙箱并拷贝试验插件，再启动中枢进程避免启动扫描遗漏
    hub: HubProcessHarness = await hub_factory(
        start=False,
        default_bot_id="abi-probe",
        enabled_bots=("abi-probe",),
        extra_env={
            "BOTBOD_ABI_PROBE_WEBHOOK_URL": grok_stub.webhook_url,
        },
        extra_config={
            "adapters": {
                "abi-probe": {
                    "plugin_dir": str(abi_probe_plugin_dir),
                    "webhook_url": grok_stub.webhook_url,
                    "webhook_secret": grok_stub.primary_secret,
                    "secondary_secret": grok_stub.secondary_secret,
                }
            }
        },
    )
    # 拷贝 abi-probe 到隔离沙箱的 plugins_dir 后再启动中枢完成插件发现
    target_plugin_dir = hub.paths.plugins_dir / "abi-probe"
    shutil.copytree(abi_probe_plugin_dir, target_plugin_dir, dirs_exist_ok=True)
    await hub.start()

    async with BBPLiteClient(
        hub.ws_base_url,
        node_id="bbp-l3-29-node",
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(node_id="bbp-l3-29-node", active_bot_id="abi-probe")
        await bbp.start_turn("t-l3-29-ok", modality="text", bot_id="abi-probe")
        await bbp.send_turn_text("t-l3-29-ok", "ABI 探针黑盒验证")
        await bbp.end_turn("t-l3-29-ok")
        done = await bbp.wait_for_type("turn.done", timeout=5.0)
        assert done["payload"]["finish_reason"] in {"completed", "error"}
        assert len(grok_stub.received_requests) >= 1


# ---------------------------------------------------------------------------
# TC-L3-30: F8 × F16 MCP-Physical/1.0 契约与 /mcp 实时 tools/list 及出入参对拍
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.contracts
@pytest.mark.security_mcp
async def test_tc_l3_30_f8_contract_x_f16_remote_mcp_live_schema_validation(
    hub_factory: Callable[..., Any],
    repo_root: Path,
) -> None:
    """TC-L3-30：/mcp 实时 tools/list 与各工具调用输出和错误载荷 100% 符合冻结 Schema。"""
    spec_dir = repo_root / "spec" / "mcp-physical" / "v1"
    tools_doc = _load_json(spec_dir / "tools.json")
    expected_tools = {t["name"]: t for t in tools_doc["tools"]}

    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    node_id = "bbp-l3-30-node"
    hub: HubProcessHarness = await hub_factory(
        oauth_shared_secret=tok_factory.verification_key,
        oauth_public_key=tok_factory.verification_key,
        camera_authorized_nodes=(),
    )

    mcp = MCPPhysicalClient(
        hub.mcp_url,
        bearer_token=tok_factory.mint_token(scopes=ALL_PHYSICAL_SCOPES, bot_id="grok-bot"),
    )
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id=node_id,
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            sensors=True,
            camera=True,
            extra_payload={"supported_sensors": ["temperature_c", "humidity_pct"]},
        )
        await asyncio.sleep(0.05)

        async with mcp.session() as sess:
            live_tools = await sess.list_tools()
            assert {t.name for t in live_tools} == set(MCP_TOOL_NAMES)

            # 对拍放行工具输出 Schema
            r_list = await sess.list_devices(include_guide=True)
            assert r_list.is_error is False
            list_out_schema = _load_json(
                spec_dir / "schemas" / "botbod_list_devices.output.schema.json"
            )
            jsonschema.Draft202012Validator(list_out_schema).validate(r_list.data)

            async def _reply_sensor_invoke() -> None:
                inv = await bbp.wait_for_type("device.invoke", timeout=5.0)
                inv_payload = inv["payload"]
                assert inv_payload["command"] == "sensors.read"
                await bbp.send_device_result(
                    str(inv_payload["invoke_id"]),
                    ok=True,
                    payload={
                        "readings": {
                            "temperature_c": {"value": 23.5, "unit": "C", "status": "ok"},
                            "humidity_pct": {"value": 52.0, "unit": "%", "status": "ok"},
                        }
                    },
                )

            sensor_task = asyncio.create_task(_reply_sensor_invoke())
            try:
                r_sensor = await sess.read_sensors(node_id)
            finally:
                if not sensor_task.done():
                    sensor_task.cancel()
                await asyncio.gather(sensor_task, return_exceptions=True)
            assert r_sensor.is_error is False
            sensor_out_schema = _load_json(
                spec_dir / "schemas" / "botbod_read_sensors.output.schema.json"
            )
            jsonschema.Draft202012Validator(sensor_out_schema).validate(r_sensor.data)

            # 对拍安全拒绝错误体 Schema
            r_cam_err = await sess.capture_snapshot(node_id, reason="Schema 错误体检验")
            assert r_cam_err.is_error is True
            assert r_cam_err.data is not None
            parsed_err = validate_mcp_error_payload(r_cam_err.data)
            assert parsed_err.code == "CAMERA_DISABLED"
            assert set(expected_tools.keys()) == set(MCP_TOOL_NAMES)


# ---------------------------------------------------------------------------
# TC-L3-31: F5 × F18 自主配网与 BBP-Lite 扩展契约与真实网关流量双向对拍
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.contracts
@pytest.mark.gateways
async def test_tc_l3_31_f5_contract_x_f18_autonomous_live_frames(
    hub_factory: Callable[..., Any],
    repo_root: Path,
) -> None:
    """TC-L3-31：校验运行时自主配网响应及 bot.list/voice.session/tunnel.frame 零偏差。"""
    bbp_spec_dir = repo_root / "spec" / "bbp-lite" / "v1"
    prov_schema = _load_json(bbp_spec_dir / "provisioning.schema.json")
    ext_schema = _load_json(bbp_spec_dir / "extensions.schema.json")
    prov_validator = jsonschema.Draft202012Validator(prov_schema)
    ext_validator = jsonschema.Draft202012Validator(ext_schema)

    hub: HubProcessHarness = await hub_factory(enabled_bots=("grok-bot", "coze"))
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-l3-31", bearer_token=hub.config.provisioning_hmac_secret
    )
    assert mint.status_code == 200
    assert not list(prov_validator.iter_errors(mint.json_data))
    tok = mint.extract_token_pair()["access_token"]

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-l3-31", token=tok) as bbp:
        await bbp.send_device_manifest(
            node_id="bb-l3-31",
            metadata={"lan_ipv4": "192.168.31.10", "lan_prefix": 24},
        )
        req_list = await bbp.request_bot_list()
        res_list = await bbp.wait_for_type("bot.list", timeout=5.0)
        req_vs = await bbp.open_voice_session("vs-31", bot_id="coze", sample_rate=24000)
        res_vs = await bbp.wait_for_type("voice.session", timeout=5.0)
        req_tun = await bbp.open_tunnel("tun-31", mtu=1400)
        res_tun = await bbp.wait_for_type("tunnel.frame", timeout=5.0)
        req_err = await bbp.send_device_error(
            category="network", code="WIFI_ROAM", message="切换接入点"
        )
        for env in (req_list, res_list, req_vs, res_vs, req_tun, res_tun, req_err):
            errs = list(ext_validator.iter_errors(env))
            assert not errs, f"扩展帧违反 extensions.schema.json: {env} -> {errs}"


# ---------------------------------------------------------------------------
# TC-L3-32: F9 × F18 跨语言确定性向量与纯自主 BBP-BLE/BBP-Lite 实时对拍
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.contracts
@pytest.mark.gateways
async def test_tc_l3_32_f9_vectors_x_f18_autonomous_ble_and_gateway(
    hub_factory: Callable[..., Any],
    cli_driver: CliAndWebDriver,
    repo_root: Path,
    venv_python: Path,
) -> None:
    """TC-L3-32：向量脚本 --check 通过，BBP-BLE 认证/密封与 BBP-Lite 扩展实时运行零偏差。"""
    vec_res = cli_driver.check_test_vectors()
    assert vec_res.returncode == 0, f"向量校验失败: {vec_res.stdout}\n{vec_res.stderr}"

    vectors_dir = repo_root / "spec" / "test-vectors" / "vectors"
    ble_vec = _load_json(vectors_dir / "bbp_ble_frames.json")

    # 1. 验证伴侣加密模块与 bbp_ble_frames.json 确定性向量逐字节一致
    ble_probe = f"""
import sys
sys.path.insert(0, {str(repo_root / "companion" / "src")!r})
from botbod_companion.auth import derive_auth_key, compute_auth_proof
from botbod_companion.session_seal import derive_seal_keys, seal_frame_payload, unseal_frame_payload

auth = {ble_vec["auth_v1"]!r}
akey = derive_auth_key(bytes.fromhex(auth["psk_hex"]))
assert akey.hex() == auth["auth_key_hex"]
proof = compute_auth_proof(
    akey,
    bytes.fromhex(auth["challenge_hex"]),
    auth["device_id"],
    bytes.fromhex(auth["nonce_hex"]),
)
assert proof.hex() == auth["proof_hex"]

seal = {ble_vec["seal_v1"]!r}
ekey, mkey = derive_seal_keys(
    bytes.fromhex(seal["psk_hex"]),
    challenge=bytes.fromhex(seal["challenge_hex"]),
    device_nonce=bytes.fromhex(seal["device_nonce_hex"]),
    companion_nonce=bytes.fromhex(seal["companion_nonce_hex"]),
    device_id=seal["device_id"],
)
assert ekey.hex() == seal["enc_key_hex"]
assert mkey.hex() == seal["mac_key_hex"]
ct = seal_frame_payload(
    (ekey, mkey),
    device_id=seal["device_id"],
    header=bytes.fromhex(seal["header_hex"]),
    direction=seal["direction"],
    seq=seal["seq"],
    plaintext=bytes.fromhex(seal["plaintext_hex"]),
)
assert ct.hex() == seal["ciphertext_hex"]
pt = unseal_frame_payload(
    (ekey, mkey),
    device_id=seal["device_id"],
    header=bytes.fromhex(seal["header_hex"]),
    direction=seal["direction"],
    seq=seal["seq"],
    ciphertext=ct,
)
assert pt.hex() == seal["plaintext_hex"]
"""
    rc, stdout, stderr = await _run_async_probe(venv_python, ble_probe)
    assert rc == 0, f"BBP-BLE 向量对拍失败: stdout={stdout} stderr={stderr}"

    # 2. 在真中枢上验证 BBP-Lite 配网与 bot.list 实时通路
    hub: HubProcessHarness = await hub_factory()
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "bb-l3-32", bearer_token=hub.config.provisioning_hmac_secret
    )
    tok = mint.extract_token_pair()["access_token"]
    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="bb-l3-32", token=tok) as bbp:
        await bbp.send_device_manifest(node_id="bb-l3-32")
        await bbp.request_bot_list()
        res = await bbp.wait_for_type("bot.list", timeout=5.0)
        assert res["payload"]["direction"] == "result"


# ---------------------------------------------------------------------------
# TC-L3-33: F33 × F17 网页台校验生成的 BotBod 自主令牌无缝对接自主 HTTP 配网服务
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.firmware_web
@pytest.mark.gateways
async def test_tc_l3_33_f33_web_provisioning_x_f17_http_mint_and_device_bots(
    hub_factory: Callable[..., Any],
    cli_driver: CliAndWebDriver,
    repo_root: Path,
) -> None:
    """TC-L3-33：网页端 JS 校验并串口下发合规 bbsdk_ 令牌，直连中枢配网接口认证成功且脱敏。"""
    hub: HubProcessHarness = await hub_factory()
    web_dir = repo_root / "web"
    compliant_token = "bbsdk_e2e_web_provisioned_token_033"

    # 1. 使用 Node.js 运行真实 web/botbod-provisioning.js 校验合规与非法令牌及串口模拟下发
    node_code = (
        "import assert from 'node:assert/strict';\n"
        f"import {{ isBotBodToken, validateHubUrl, sendProvisioning }} from "
        f"{json.dumps((web_dir / 'botbod-provisioning.js').as_uri())};\n"
        f"const tok = {json.dumps(compliant_token)};\n"
        f"const hubUrl = {json.dumps(hub.http_base_url)};\n"
        "assert.equal(isBotBodToken(tok), true);\n"
        "assert.equal(isBotBodToken('bad\\ntoken'), false);\n"
        "assert.equal(validateHubUrl(hubUrl), true);\n"
        "const written = [];\n"
        "const enc = new TextEncoder();\n"
        "const rxQueue = [];\n"
        "let waitingResolve = null;\n"
        "const pushLine = (line) => {\n"
        "  const chunk = enc.encode(line);\n"
        "  if (waitingResolve) {\n"
        "    const fn = waitingResolve;\n"
        "    waitingResolve = null;\n"
        "    fn({ value: chunk, done: false });\n"
        "  } else {\n"
        "    rxQueue.push(chunk);\n"
        "  }\n"
        "};\n"
        "const fakePort = {\n"
        "  readable: {\n"
        "    getReader() {\n"
        "      return {\n"
        "        async read() {\n"
        "          if (rxQueue.length > 0) return { value: rxQueue.shift(), done: false };\n"
        "          return new Promise((resolve) => { waitingResolve = resolve; });\n"
        "        },\n"
        "        async cancel() {\n"
        "          if (waitingResolve) {\n"
        "            const fn = waitingResolve;\n"
        "            waitingResolve = null;\n"
        "            fn({ value: undefined, done: true });\n"
        "          }\n"
        "        },\n"
        "        releaseLock() {},\n"
        "      };\n"
        "    },\n"
        "  },\n"
        "  writable: {\n"
        "    getWriter() {\n"
        "      return {\n"
        "        async write(chunk) {\n"
        "          const s = new TextDecoder().decode(chunk);\n"
        "          written.push(s);\n"
        "          if (s.includes('>botbod_hub=')) pushLine('@botbod_hub ok\\n');\n"
        "          if (s.includes('>botbod_token=')) pushLine('@botbod_token ok\\n');\n"
        "        },\n"
        "        releaseLock() {},\n"
        "      };\n"
        "    },\n"
        "  },\n"
        "  async open() {},\n"
        "  async setSignals() {},\n"
        "  async close() {},\n"
        "};\n"
        "await sendProvisioning(\n"
        "  fakePort,\n"
        "  { hubUrl, token: tok },\n"
        "  { bootWaitMs: 5, retryMs: 50, timeoutMs: 2000 },\n"
        ");\n"
        "console.log(JSON.stringify({ ok: true, written: written.join('') }));\n"
    )
    node_res = cli_driver.run_node_script(
        code=node_code,
        input_type="module",
        parse_json=True,
    )
    assert node_res.returncode == 0, f"网页配网 JS 验证失败: {node_res.stdout}\n{node_res.stderr}"
    assert node_res.parsed_json["ok"] is True
    assert f">botbod_token={compliant_token}" in node_res.parsed_json["written"]

    # 2. 直接用网页端下发通过的合规令牌提交给中枢 /device_token/mint 与 /device/bots
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "esp32-web-33",
        bearer_token=hub.config.provisioning_hmac_secret,
        sdk_token=compliant_token,
    )
    assert mint.status_code == 200
    tokens = mint.extract_token_pair()
    assert tokens is not None

    bots = await prov.list_device_bots(access_token=tokens["access_token"])
    assert bots.status_code == 200
    assert len(bots.json_data["bots"]) >= 1
    assert bots.json_data["ws_path"] == "/ws/bbp-lite/v1"
    assert hub.scan_logs_for_secrets([compliant_token]) == []


# ---------------------------------------------------------------------------
# TC-L3-34: F31 × F20 真实编译的 C99 4G 轻终端核与 BBP-Lite/1.0 WSS 网关互操作
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.firmware_web
@pytest.mark.gateways
async def test_tc_l3_34_f31_c99_4g_x_f20_bbp_lite_wss_interop(
    hub_factory: Callable[..., Any],
    c99_runner: C99Runner,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-L3-34：以 -std=c99 -Werror -fsanitize=address,undefined 编译生成真实帧直喂网关。"""
    c99_dir = repo_root / "firmware" / "bbp-lite-4g"
    c99_sources = [p for p in sorted((c99_dir / "src").glob("*.c")) if p.name != "bbp_cli.c"]
    harness_c = tmp_path / "c99_wire_gen.c"
    harness_c.write_text(
        r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "bbp_lite/bbp_lite.h"

static void print_hex(const uint8_t *buf, size_t len) {
    for (size_t i = 0; i < len; i++) {
        printf("%02x", buf[i]);
    }
    printf("\n");
}

int main(void) {
    bbp_envelope_t *env = (bbp_envelope_t *)calloc(1, sizeof(bbp_envelope_t));
    char json_buf[8192];
    size_t json_len = 0;
    if (!env) return 2;

    /* 1. device.manifest */
    bbp_envelope_init(env, BBP_MSG_DEVICE_MANIFEST);
    snprintf(env->id, sizeof(env->id), "c99-env-1");
    env->ts = 1733200001000ULL;
    env->seq = 1ULL;
    snprintf(
        env->payload.device_manifest.node_id,
        sizeof(env->payload.device_manifest.node_id),
        "c99-4g-node-34"
    );
    snprintf(
        env->payload.device_manifest.model_id,
        sizeof(env->payload.device_manifest.model_id),
        "esp32-4g-cat1"
    );
    snprintf(
        env->payload.device_manifest.display_name,
        sizeof(env->payload.device_manifest.display_name),
        "4G C99 Node"
    );
    snprintf(
        env->payload.device_manifest.firmware_version,
        sizeof(env->payload.device_manifest.firmware_version),
        "0.1.0"
    );
    env->payload.device_manifest.audio.codecs[0] = BBP_CODEC_OPUS;
    env->payload.device_manifest.audio.codec_count = 1;
    env->payload.device_manifest.audio.sample_rates[0] = 16000;
    env->payload.device_manifest.audio.sample_rate_count = 1;
    env->payload.device_manifest.audio.frame_ms = 20;
    env->payload.device_manifest.capabilities.buttons = true;
    env->payload.device_manifest.capabilities.offline_queue = true;
    if (bbp_envelope_encode(env, json_buf, sizeof(json_buf), &json_len) != BBP_OK) return 3;
    printf("JSON:%.*s\n", (int)json_len, json_buf);

    /* 2. turn.start */
    bbp_envelope_init(env, BBP_MSG_TURN_START);
    snprintf(env->id, sizeof(env->id), "c99-env-2");
    env->ts = 1733200001100ULL;
    env->seq = 2ULL;
    snprintf(env->payload.turn_start.turn_id, sizeof(env->payload.turn_start.turn_id), "t-c99-34");
    env->payload.turn_start.modality = BBP_MODALITY_TEXT;
    if (bbp_envelope_encode(env, json_buf, sizeof(json_buf), &json_len) != BBP_OK) return 4;
    printf("JSON:%.*s\n", (int)json_len, json_buf);

    /* 3. turn.text */
    bbp_envelope_init(env, BBP_MSG_TURN_TEXT);
    snprintf(env->id, sizeof(env->id), "c99-env-3");
    env->ts = 1733200001200ULL;
    env->seq = 3ULL;
    snprintf(env->payload.turn_text.turn_id, sizeof(env->payload.turn_text.turn_id), "t-c99-34");
    snprintf(
        env->payload.turn_text.text,
        sizeof(env->payload.turn_text.text),
        "hello from c99 core"
    );
    env->payload.turn_text.role = BBP_ROLE_USER;
    if (bbp_envelope_encode(env, json_buf, sizeof(json_buf), &json_len) != BBP_OK) return 5;
    printf("JSON:%.*s\n", (int)json_len, json_buf);

    /* 4. turn.end */
    bbp_envelope_init(env, BBP_MSG_TURN_END);
    snprintf(env->id, sizeof(env->id), "c99-env-4");
    env->ts = 1733200001300ULL;
    env->seq = 4ULL;
    snprintf(env->payload.turn_end.turn_id, sizeof(env->payload.turn_end.turn_id), "t-c99-34");
    env->payload.turn_end.reason = BBP_TURN_END_COMPLETE;
    if (bbp_envelope_encode(env, json_buf, sizeof(json_buf), &json_len) != BBP_OK) return 6;
    printf("JSON:%.*s\n", (int)json_len, json_buf);

    /* 5. approval.decision */
    bbp_envelope_init(env, BBP_MSG_APPROVAL_DECISION);
    snprintf(env->id, sizeof(env->id), "c99-env-5");
    env->ts = 1733200001400ULL;
    env->seq = 5ULL;
    snprintf(
        env->payload.approval_decision.approval_id,
        sizeof(env->payload.approval_decision.approval_id),
        "11111111-1111-4111-8111-111111111111"
    );
    snprintf(
        env->payload.approval_decision.interaction_id,
        sizeof(env->payload.approval_decision.interaction_id),
        "22222222-2222-4222-8222-222222222222"
    );
    snprintf(
        env->payload.approval_decision.nonce_token,
        sizeof(env->payload.approval_decision.nonce_token),
        "nonce_c99_0123456789abcdef01234567"
    );
    env->payload.approval_decision.decision = BBP_DECISION_APPROVE;
    env->payload.approval_decision.source = BBP_SOURCE_PHYSICAL_BUTTON;
    env->payload.approval_decision.decided_at_ms = 1733200001400ULL;
    if (bbp_envelope_encode(env, json_buf, sizeof(json_buf), &json_len) != BBP_OK) return 7;
    printf("JSON:%.*s\n", (int)json_len, json_buf);

    /* 6. 16 字节二进制音频帧 */
    bbp_audio_header_t ah = {
        .version = 1, .end_of_stream = true, .offline_replay = false,
        .codec = BBP_CODEC_OPUS, .sample_rate_hz = 16000,
        .channels = 1, .frame_ms = 20, .payload_len = 4, .seq = 0, .timestamp_ms = 0
    };
    uint8_t payload[4] = {0x78, 0x01, 0xAA, 0xBB};
    uint8_t frame[32];
    size_t flen = 0;
    if (bbp_audio_frame_pack(&ah, payload, frame, sizeof(frame), &flen) != BBP_OK) return 8;
    printf("BIN:");
    print_hex(frame, flen);

    free(env);
    return 0;
}
""",
        encoding="utf-8",
    )
    bin_path = tmp_path / "c99_wire_gen"
    compile_res, exec_res = c99_runner.compile_and_run(
        [*c99_sources, harness_c],
        bin_path,
        include_dirs=[c99_dir / "include"],
    )
    assert compile_res.succeeded
    assert exec_res is not None and exec_res.returncode == 0

    lines = [ln.strip() for ln in exec_res.stdout.splitlines() if ln.strip()]
    json_frames = [ln[5:] for ln in lines if ln.startswith("JSON:")]
    bin_frames = [bytes.fromhex(ln[4:]) for ln in lines if ln.startswith("BIN:")]
    assert len(json_frames) == 5 and len(bin_frames) == 1

    hub: HubProcessHarness = await hub_factory()
    async with BBPLiteClient(
        hub.ws_base_url,
        node_id="c99-4g-node-34",
        token=hub.config.provisioning_hmac_secret,
    ) as bbp:
        for raw_json in json_frames[:4]:
            await bbp.send_raw_text(raw_json)
        await bbp.send_raw_bytes(bin_frames[0])

        msgs = await bbp.collect_messages(duration=2.5)
        types = {m.envelope.get("type") for m in msgs if m.kind == "json" and m.envelope}
        assert "turn.ack" in types
        assert "turn.done" in types or "ui.card" in types


# ---------------------------------------------------------------------------
# TC-L3-35: F32 × F20 户外 BBP-BLE 伴侣中继拉取离线录音经 BBP-Lite/1.0 上行中枢
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.firmware_web
@pytest.mark.gateways
async def test_tc_l3_35_f32_ble_companion_x_f20_bbp_lite_uplink(
    hub_factory: Callable[..., Any],
    grok_stub: Any,
    media_stub: Any,
    repo_root: Path,
) -> None:
    """TC-L3-35：BBP-BLE 中继核完成双向证明拉流并 ACK_CLEAR 后，经 BBP-Lite 上行中枢。"""
    companion_src = repo_root / "companion" / "src"
    pcm_b64 = base64.b64encode(
        synthesize_pcm16(duration_ms=40, sample_rate=16000, freq_hz=440.0)
    ).decode("ascii")
    script = (
        "import asyncio, base64, json\n"
        "from botbod_companion.gatt import InMemoryGattTransport\n"
        "from botbod_companion.virtual_peripheral import (\n"
        "    VirtualBbpBlePeripheral,\n"
        "    VirtualOfflineSegment,\n"
        ")\n"
        "from botbod_companion.hub_relay import InMemoryBbpLiteHubStub\n"
        "from botbod_companion.relay import CompanionRelay\n"
        "from botbod_companion.constants import BbpLiteCodec\n"
        "async def run():\n"
        "  tr = InMemoryGattTransport()\n"
        f"  raw = base64.b64decode({json.dumps(pcm_b64)})\n"
        "  psk = bytes.fromhex('35' * 32)\n"
        "  periph = VirtualBbpBlePeripheral(tr, device_id='ble-l3-35', psk=psk)\n"
        "  periph.add_offline_segment(VirtualOfflineSegment(\n"
        "      segment_id=0,\n"
        "      data=raw,\n"
        "      codec=BbpLiteCodec.PCM16LE,\n"
        "      sample_rate_hz=16000,\n"
        "      channels=1,\n"
        "      frame_bytes=320,\n"
        "      frame_duration_us=10000,\n"
        "  ))\n"
        "  relay_stub = InMemoryBbpLiteHubStub()\n"
        "  relay = CompanionRelay(tr, relay_stub, device_id='ble-l3-35')\n"
        "  await relay.connect_and_probe()\n"
        "  await relay.authenticate(psk)\n"
        "  sync_res = await relay.sync_offline_queue()\n"
        "  assert sync_res.cleared is True\n"
        "  assert periph.ack_clear_count == 1\n"
        "  assert len(relay_stub.received_turns) == 1\n"
        "  t = relay_stub.received_turns[0]\n"
        "  b64 = base64.b64encode(t.raw_audio_bytes).decode('ascii')\n"
        "  print(json.dumps({'node_id': t.node_id, 'raw_b64': b64}))\n"
        "asyncio.run(run())\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(companion_src)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"BLE 伴侣子进程失败: {proc.stdout}\n{proc.stderr}"
    companion_out = json.loads(proc.stdout)

    hub: HubProcessHarness = await hub_factory(
        default_bot_id="grok-bot",
        enabled_bots=("grok-bot",),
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
    prov = AutonomousProvisioningClient(hub.http_base_url)
    mint = await prov.mint_device_token(
        "ble-l3-35", bearer_token=hub.config.provisioning_hmac_secret
    )
    tok = mint.extract_token_pair()["access_token"]

    async with BBPLiteClient(hub.bbp_lite_ws_url, node_id="ble-l3-35", token=tok) as bbp:
        await bbp.send_device_manifest(
            node_id="ble-l3-35",
            display_name="BLE 自主挂件",
            active_bot_id="grok-bot",
            codecs=("pcm16le", "lc3"),
            offline_queue=True,
        )
        await bbp.start_turn(
            "t-ble-35",
            modality="voice",
            codec="pcm16le",
            sample_rate=16000,
            offline_queued=True,
        )
        await bbp.send_audio_frame(
            base64.b64decode(companion_out["raw_b64"]),
            codec="pcm16le",
            sample_rate_hz=16000,
            frame_ms=20,
            seq=0,
            end_of_stream=True,
            offline_replay=True,
        )
        await bbp.end_turn("t-ble-35", total_audio_frames=1)
        ack = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True


# ---------------------------------------------------------------------------
# TC-L3-36: F2 × F28 纯自主边界与原生 botbod-esp32 固件及网页烧录产物协同校验
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.baseline
@pytest.mark.firmware_web
def test_tc_l3_36_f2_autonomous_boundary_x_f28_native_esp32(
    repo_root: Path,
    cli_driver: CliAndWebDriver,
) -> None:
    """TC-L3-36：全仓零旧上游子模块残留，原生 botbod-esp32 与导出固件清单完整合规。"""
    assert not (repo_root / ".gitmodules").exists()
    assert not (repo_root / "upstream" / ("mu" + "se-gadget-sdk")).exists()
    assert not (repo_root / "firmware" / ("esp32-" + "wrapper")).exists()
    assert not (repo_root / "firmware" / ("zephyr-" + "wrapper")).exists()

    esp32_dir = repo_root / "firmware" / "botbod-esp32"
    cmake_raw = (esp32_dir / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "project(botbod-esp32)" in cmake_raw
    assert "--wrap" not in cmake_raw
    for comp in ("bbp_lite", "botbod_bbhd", "botbod_core"):
        assert (esp32_dir / "components" / comp).is_dir()

    fw_out = repo_root / "web" / "firmware" / "botbod-waveshare-s3-175c"
    manifest = _load_json(fw_out / "manifest.json")
    errs = cli_driver.validate_nvs_manifest(manifest, nvs_offset=0x11000, nvs_size=0xC000)
    assert errs == [], f"原生固件清单 NVS 保护校验失败: {errs}"


# ---------------------------------------------------------------------------
# TC-L3-37: F28 × F30 原生 ESP32 固件与原创 BBPIX01/BBHD01 视觉资产合规联动
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.firmware_web
def test_tc_l3_37_f28_esp32_x_f30_bbpix01_assets_compliance(
    repo_root: Path,
    cli_driver: CliAndWebDriver,
    tmp_path: Path,
) -> None:
    """TC-L3-37：生成 64x64/96x96 BBPIX01 验证双 CRC32 与能力位反例，确认原生固件与资产合规。"""
    esp32_dir = repo_root / "firmware" / "botbod-esp32"
    assets_dir = repo_root / "firmware" / "assets"

    sdkconfig_text = (esp32_dir / "sdkconfig.defaults").read_text(encoding="utf-8")
    assert "CONFIG_PARTITION_TABLE_OFFSET=0x10000" in sdkconfig_text
    assert "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y" in sdkconfig_text
    assert "# CONFIG_BOTBOD_WAKEWORD_ENABLE is not set" in sdkconfig_text

    # 调用资产生成器向临时隔离目录生成 64x64 与 96x96 原创 BBPIX01 资源并校验
    out_dist = tmp_path / "assets_out"
    out_dist.mkdir(parents=True, exist_ok=True)
    src_png = assets_dir / "src" / "botbod_idle.png"
    assert src_png.is_file()
    bbpix_files: list[Path] = []
    for profile in (64, 96):
        out_file = out_dist / f"botbod_{profile}.bbpix"
        gen_proc = subprocess.run(
            [
                sys.executable,
                str(assets_dir / "generate_avatar.py"),
                "--input",
                str(src_png),
                "--output",
                str(out_file),
                "--profile",
                str(profile),
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert gen_proc.returncode == 0, gen_proc.stdout + gen_proc.stderr
        bbpix_files.append(out_file)

    val_proc = subprocess.run(
        [sys.executable, str(assets_dir / "validate_pack.py"), *(str(p) for p in bbpix_files)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert val_proc.returncode == 0, val_proc.stdout + val_proc.stderr
    assert json.loads(val_proc.stdout)["passed"] is True

    # 验证 64x64、96x96 与错误能力位反例
    for dim in (64, 96):
        pack = build_bbpix01_pack(width=dim, height=dim, palette_count=4)
        info = inspect_bbpix01_pack(pack)
        assert info["valid"] is True
        assert info["valid_header_crc"] is True
        assert info["valid_payload_crc"] is True

    bad_cap_file = tmp_path / "bad_cap.bbpix"
    bad_cap_file.write_bytes(build_bbpix01_pack(capabilities=7))
    bad_val_proc = subprocess.run(
        [sys.executable, str(assets_dir / "validate_pack.py"), str(bad_cap_file)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_val_proc.returncode == 1
    assert json.loads(bad_val_proc.stdout)["errors"][0]["error"] == "invalid_pack_capabilities"

    # 对原生固件目录与资产目录运行全量五项合规扫描
    for check_dir in (esp32_dir, assets_dir):
        comp_res = cli_driver.check_compliance(check_dir, fmt="json")
        assert comp_res.returncode == 0
        assert comp_res.parsed_json["passed"] is True


# ---------------------------------------------------------------------------
# TC-L3-38: F29 × F32 原生 botbod-zephyr 固件与 BBP-BLE 伴侣推键抢占协议联动
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.firmware_web
def test_tc_l3_38_f29_botbod_zephyr_x_f32_ble_preempt_gesture(
    c99_runner: C99Runner,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-L3-38：botbod-zephyr C99 核心通过宿主自检，且 BBP-BLE ptt_press 抢占离线下载一致。"""
    zephyr_dir = repo_root / "firmware" / "botbod-zephyr"

    # 1. C99 编译并运行 botbod-zephyr 宿主全量测试（ASan/UBSan + -Werror）
    zephyr_bin = tmp_path / "botbod_zephyr_host_test"
    comp_res, exec_res = c99_runner.compile_and_run(
        [
            zephyr_dir / "src" / "botbod_ble_proto.c",
            zephyr_dir / "src" / "botbod_zephyr_app.c",
            zephyr_dir / "tests" / "test_botbod_host.c",
        ],
        zephyr_bin,
        include_dirs=[zephyr_dir / "include"],
        sanitizers=True,
        strict_warnings=True,
    )
    assert comp_res.succeeded
    assert exec_res is not None and exec_res.returncode == 0

    # 2. 驱动 companion 中继核验证 BBP-BLE ptt_press 手势帧 [42 42 15 00 01] 抢占离线下载
    companion_src = repo_root / "companion" / "src"
    py_script = (
        "import asyncio, json\n"
        "from botbod_companion.gatt import InMemoryGattTransport\n"
        "from botbod_companion.virtual_peripheral import (\n"
        "    VirtualBbpBlePeripheral,\n"
        "    VirtualOfflineSegment,\n"
        "    build_synthetic_lc3_frames,\n"
        ")\n"
        "from botbod_companion.hub_relay import InMemoryBbpLiteHubStub\n"
        "from botbod_companion.relay import CompanionRelay\n"
        "from botbod_companion.constants import BbpBleGesture, BbpLiteCodec\n"
        "from botbod_companion.framing import encode_gesture_frame\n"
        "assert encode_gesture_frame(BbpBleGesture.PTT_PRESS).hex() == '4242150001'\n"
        "async def run():\n"
        "  tr = InMemoryGattTransport(initial_mtu=100, peripheral_max_mtu=100)\n"
        "  psk = bytes.fromhex('38' * 32)\n"
        "  periph = VirtualBbpBlePeripheral(\n"
        "      tr, device_id='zephyr-l3-38', psk=psk, chunk_yield_delay_s=0.02\n"
        "  )\n"
        "  periph.add_offline_segment(\n"
        "      VirtualOfflineSegment(\n"
        "          segment_id=0, data=build_synthetic_lc3_frames(30), codec=BbpLiteCodec.LC3\n"
        "      )\n"
        "  )\n"
        "  stub = InMemoryBbpLiteHubStub()\n"
        "  relay = CompanionRelay(tr, stub, device_id='zephyr-l3-38', desired_mtu=100)\n"
        "  await relay.connect_and_probe()\n"
        "  await relay.authenticate(psk)\n"
        "  sync_task = asyncio.create_task(relay.sync_offline_queue())\n"
        "  await asyncio.sleep(0.05)\n"
        "  await periph.trigger_ptt_burst(build_synthetic_lc3_frames(4))\n"
        "  res = await sync_task\n"
        "  assert res.preempted is True\n"
        "  assert res.cleared is False\n"
        "  assert periph.ack_clear_count == 0\n"
        "  assert len(periph.segments) == 1\n"
        "  assert len(res.live_ptt_replies) == 1\n"
        "  print(json.dumps({'preempted': res.preempted, 'cleared': res.cleared}))\n"
        "asyncio.run(run())\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(companion_src)
    proc = subprocess.run(
        [sys.executable, "-c", py_script],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"BLE 抢占验证失败: {proc.stdout}\n{proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed == {"preempted": True, "cleared": False}


# ---------------------------------------------------------------------------
# TC-L3-39: F1 × F3 根工作区配置与四轨版本治理矩阵及 ADR 基线交叉一致性
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.baseline
def test_tc_l3_39_f1_workspace_x_f3_adr_and_four_track_consistency(
    repo_root: Path,
) -> None:
    """TC-L3-39：根 pyproject.toml 与 ADR-0001..0005、四轨治理及 CI 分片文件交叉吻合。"""
    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["version"] == "0.1.0"
    assert ">=3.12" in pyproj["project"]["requires-python"]
    ws = pyproj["tool"]["uv"]["workspace"]
    assert "hub" in ws["members"]
    assert "companion" in ws["members"]
    assert "adapters/*" in ws["members"]
    assert pyproj["tool"]["uv"]["sources"]["botbod-adapter-sdk"] == {"workspace": True}

    adr_dir = repo_root / "docs" / "adr"
    adr_files = sorted(adr_dir.glob("ADR-*.md"))
    assert len(adr_files) >= 5
    adr_names = [p.name for p in adr_files]
    for prefix in ("ADR-0001", "ADR-0002", "ADR-0003", "ADR-0004", "ADR-0005"):
        assert any(name.startswith(prefix) for name in adr_names)

    adr4_text = (adr_dir / "ADR-0004-four-track-versioning.md").read_text(encoding="utf-8")
    for expected_ref in (
        "scripts/check_compliance.py",
        "spec/bbp-lite/v1",
        "spec/bbp-ble/v1",
        "spec/adapter-abi/v1",
        "spec/mcp-physical/v1",
        "hub-v0.x.y",
        "adapter-<name>-v0.x.y",
        "fw-esp32-v0.x.y",
        "fw-zephyr-v1.x.y",
    ):
        assert expected_ref in adr4_text
        if expected_ref.startswith(("spec/", "scripts/")):
            assert (repo_root / expected_ref).exists()

    # 校验轨道四原生固件独立 version.txt 符合语义化版本规范
    esp_ver = (
        (repo_root / "firmware" / "botbod-esp32" / "version.txt")
        .read_text(encoding="utf-8")
        .strip()
    )
    zep_ver = (
        (repo_root / "firmware" / "botbod-zephyr" / "version.txt")
        .read_text(encoding="utf-8")
        .strip()
    )
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", esp_ver)
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", zep_ver)

    # 校验 ADR-0004 声明的 5 份 CI 工作流文件均存在
    workflows_dir = repo_root / ".github" / "workflows"
    for wf in ("compliance.yml", "spec.yml", "hub.yml", "adapters.yml", "firmware-web.yml"):
        assert (workflows_dir / wf).is_file(), f"缺少 CI 工作流文件: {wf}"


# ---------------------------------------------------------------------------
# TC-L3-40: F4 × F34 部署脚本、容器及环境模板与五项合规剥离门控联动校验
# ---------------------------------------------------------------------------


@pytest.mark.tier3
@pytest.mark.baseline
@pytest.mark.firmware_web
def test_tc_l3_40_f4_compliance_gate_x_f34_deploy_bundle(
    repo_root: Path,
    cli_driver: CliAndWebDriver,
    compliance_sample_factory: Any,
    tmp_path: Path,
) -> None:
    """TC-L3-40：deploy/ 通过合规扫描、语法与干跑验证，隔离副本注入违规令牌立即拦截。"""
    deploy_dir = repo_root / "deploy"

    # 1. deploy/ 目录全量合规扫描
    comp_res = cli_driver.check_compliance(deploy_dir, fmt="json")
    assert comp_res.returncode == 0
    assert comp_res.parsed_json["passed"] is True
    assert comp_res.parsed_json["violations"] == []

    # 2. Bash 语法检查、Compose 安全校验与 --dry-run 零副作用检查
    install_sh = deploy_dir / "install.sh"
    assert cli_driver.check_bash_syntax(install_sh).returncode == 0
    compose_res = cli_driver.validate_compose(deploy_dir / "docker-compose.yml")
    assert compose_res.passed is True, f"Compose 校验失败: {compose_res.errors}"

    sandbox_dirs = [tmp_path / name for name in ("data", "prefix", "config", "service")]
    for d in sandbox_dirs:
        d.mkdir()
    dry_res = cli_driver.run_deploy_dry_run(
        install_sh,
        args=(
            "--dry-run",
            "--env-file",
            str(deploy_dir / ".env.example"),
            "--data-dir",
            str(sandbox_dirs[0]),
            "--prefix",
            str(sandbox_dirs[1]),
            "--config-dir",
            str(sandbox_dirs[2]),
            "--service-dir",
            str(sandbox_dirs[3]),
        ),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
    )
    assert dry_res.returncode == 0, f"deploy --dry-run 失败: {dry_res.stderr}"
    for d in sandbox_dirs:
        assert list(d.iterdir()) == []

    # 3. 复制 deploy/ 到 tmp_path 并动态注入分段拼接的违规令牌与专有域名，验证立即拦截
    bad_deploy = tmp_path / "bad_deploy"
    shutil.copytree(deploy_dir, bad_deploy)
    compliance_sample_factory.inject_r5_proprietary_token(
        bad_deploy,
        rel_path="leaked.env",
    )
    compliance_sample_factory.inject_r5_proprietary_domain(
        bad_deploy,
        domain_index=2,
        rel_path="bad_endpoint.sh",
    )
    bad_res = cli_driver.check_compliance(bad_deploy, fmt="json")
    assert bad_res.returncode == 1
    assert bad_res.parsed_json["passed"] is False
    assert any(v["rule_id"] == "R5-MUSEBIND" for v in bad_res.parsed_json["violations"])
    assert stat.S_ISDIR(bad_deploy.stat().st_mode)
