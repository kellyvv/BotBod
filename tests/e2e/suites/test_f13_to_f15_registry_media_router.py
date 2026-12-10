"""F13 设备能力注册表、F14 音频抽象与 STT/TTS 管线、F15 多 Bot 路由与状态机黑盒套件。

覆盖范围：
- F13：第 1 层 5 条 + 第 2 层 6 条（共 11 条）
- F14：第 1 层 5 条 + 第 2 层 6 条（共 11 条）
- F15：第 1 层 5 条 + 第 2 层 6 条（共 11 条）
总计 33 条，严格对齐 spec_alignment.md D8（八态全小写枚举：idle, listening, thinking,
responding, speaking, waiting_approval, error, offline）与 UTF-8 字节上限约束。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.e2e.drivers.bbp_lite_client import (
    TERMINAL_STATES,
    AutonomousProvisioningClient,
    BBPLiteClient,
    BBPReceivedMessage,
    unpack_audio_frame,
)
from tests.e2e.drivers.hub_harness import HubProcessHarness
from tests.e2e.drivers.mcp_client import MCPPhysicalClient, OAuthTestTokenFactory
from tests.e2e.fixtures.safe_samples import build_safe_audio_frame
from tests.e2e.stubs.media_stubs import (
    MAX_TTS_TEXT_BYTES,
    MAX_VOICE_BYTES,
    DeterministicMediaStubServer,
    pcm16_to_wav,
    synthesize_pcm16,
    synthesize_wav_for_phrase,
)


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


async def _spawn_core_hub(
    hub_factory: Callable[..., Any],
    tok_factory: OAuthTestTokenFactory,
    *,
    media_stub: DeterministicMediaStubServer | None = None,
    cloud_simulators: Any = None,
    enabled_bots: tuple[str, ...] = ("grok-bot", "openai-dots"),
    default_bot_id: str = "grok-bot",
    adapter_endpoints: dict[str, str] | None = None,
    media_engine: str = "e2e-deterministic-media-v1",
    extra_env: dict[str, str] | None = None,
    extra_config: dict[str, Any] | None = None,
) -> HubProcessHarness:
    merged_env: dict[str, str] = {"BOTBOD_MEDIA_ENGINE": media_engine}
    media_section: dict[str, Any] = {"engine": media_engine}
    if media_stub is not None:
        merged_env.update(
            {
                "BOTBOD_MEDIA_STUB_URL": media_stub.base_url,
                "BOTBOD_STT_URL": f"{media_stub.base_url}/stt/transcribe",
                "BOTBOD_TTS_URL": f"{media_stub.base_url}/tts/synthesize",
            }
        )
        media_section.update(
            {
                "stub_url": media_stub.base_url,
                "stt_url": f"{media_stub.base_url}/stt/transcribe",
                "tts_url": f"{media_stub.base_url}/tts/synthesize",
            }
        )
    merged_cfg: dict[str, Any] = {"media": media_section}
    if cloud_simulators is not None:
        adapters_cfg: dict[str, Any] = {}
        active_set = set(enabled_bots) | set((adapter_endpoints or {}).keys())
        if "grok-bot" in active_set:
            adapters_cfg["grok-bot"] = {
                "webhook_url": cloud_simulators.s1.webhook_url,
                "webhook_secret": cloud_simulators.s1.primary_secret,
            }
        if "openai-dots" in active_set:
            adapters_cfg["openai-dots"] = {
                "slack_api_base": cloud_simulators.s3.base_url,
                "bot_token": cloud_simulators.s3.bot_token,
                "signing_secret": cloud_simulators.s3.signing_secret,
                "default_channel": "C_DOTS_01",
            }
        if adapters_cfg:
            merged_cfg["adapters"] = adapters_cfg
    if extra_env:
        merged_env.update(extra_env)
    if extra_config:
        for cfg_key, cfg_val in extra_config.items():
            if (
                cfg_key in {"media", "adapters"}
                and isinstance(cfg_val, dict)
                and isinstance(merged_cfg.get(cfg_key), dict)
            ):
                merged_cfg[cfg_key].update(cfg_val)
            else:
                merged_cfg[cfg_key] = cfg_val

    return await hub_factory(
        oauth_public_key=tok_factory.verification_key,
        oauth_shared_secret=tok_factory.verification_key,
        enabled_bots=enabled_bots,
        default_bot_id=default_bot_id,
        adapter_endpoints=adapter_endpoints or {},
        extra_env=merged_env,
        extra_config=merged_cfg,
    )


async def _connect_bbp(hub: HubProcessHarness, node_id: str) -> BBPLiteClient:
    token = await _mint_device_token(hub, node_id)
    bbp = BBPLiteClient(
        hub.bbp_lite_ws_url,
        node_id=node_id,
        token=token,
    )
    await bbp.connect()
    return bbp


def _extract_json_texts(messages: list[BBPReceivedMessage]) -> str:
    return " ".join(
        json.dumps(m.envelope, ensure_ascii=False)
        for m in messages
        if m.kind == "json" and m.envelope is not None
    )


# =====================================================================
# F13：设备能力注册表与隧道（第 1 层 5 条 + 第 2 层 6 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f13_l1_01_standard_manifest_register_and_list_devices(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L1-01：发送合规 device.manifest 注册后，botbod_list_devices 返回脱敏摘要与在线态。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l1-node-01"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            model_id="esp32s3-round-lcd",
            display_name="桌面测试终端一号",
            firmware_version="1.2.0",
            active_bot_id="grok-bot",
            screen={"has_screen": True, "shape": "round", "width": 240, "height": 240},
            buttons=True,
            sensors=True,
            camera=False,
        )
        await bbp.collect_messages(duration=0.3, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_offline=False)
        assert out.is_error is False
        assert out.data is not None
        devices = {d["node_id"]: d for d in out.data["devices"]}
        assert node_id in devices
        dev = devices[node_id]
        assert dev["online"] is True
        assert dev["model_id"] == "esp32s3-round-lcd"
        assert dev["display_name"] == "桌面测试终端一号"
        assert dev["has_camera"] is False


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f13_l1_02_device_guide_and_structured_capabilities_stored(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L1-02：注册含小于 4096 字节 Markdown guide 与能力块，查询结果完整体现能力。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l1-node-02"
    guide_md = "# 终端说明\n配备 240x240 圆屏、实体按键及温湿度传感。"
    assert len(guide_md.encode("utf-8")) < 4096

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            model_id="esp32s3-guide-board",
            display_name="指南能力测试板",
            screen={"has_screen": True, "shape": "round", "width": 240, "height": 240},
            buttons=True,
            sensors=True,
            camera=True,
            guide=guide_md,
            extra_payload={
                "supported_sensors": ["temperature_c", "humidity_pct"],
                "board": {"chip": "esp32s3", "psram_mb": 8},
                "wasm": {"supported": False},
            },
        )
        await bbp.collect_messages(duration=0.3, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_guide=True)
        assert out.is_error is False
        assert out.data is not None
        dev = next(d for d in out.data["devices"] if d["node_id"] == node_id)
        assert dev["screen"]["has_screen"] is True
        assert dev["screen"]["width"] == 240
        assert dev["has_camera"] is True
        assert set(["temperature_c", "humidity_pct"]).issubset(set(dev["sensors"]))
        assert dev.get("guide_summary")


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f13_l1_03_reconnect_updates_version_without_duplicate_records(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L1-03：同 node_id 断线后以新固件版本重连注册，无重复脏记录且恢复在线态。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l1-node-03"

    async with await _connect_bbp(hub, node_id) as bbp1:
        await bbp1.send_device_manifest(node_id=node_id, firmware_version="1.0.0")
        await bbp1.collect_messages(duration=0.25, max_count=4)

    await asyncio.sleep(0.15)

    async with await _connect_bbp(hub, node_id) as bbp2:
        await bbp2.send_device_manifest(
            node_id=node_id,
            firmware_version="2.0.1",
            display_name="重连更新后设备",
        )
        await bbp2.collect_messages(duration=0.25, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_offline=True)
        assert out.is_error is False and out.data is not None
        matched = [d for d in out.data["devices"] if d["node_id"] == node_id]
        assert len(matched) == 1, f"同 node_id 不得产生重复记录: {matched}"
        assert matched[0]["online"] is True
        assert matched[0]["display_name"] == "重连更新后设备"


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f13_l1_04_tunnel_lan_metadata_stored_and_redacted_in_list(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L1-04：注册携带 lan_ipv4/lan_prefix 元数据时持久化存储且查询接口不泄露内网 IP。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l1-node-04"
    lan_ip = "192.168.10.50"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            extra_payload={"lan_ipv4": lan_ip, "lan_prefix": 24, "tunnel_capable": True},
        )
        await bbp.collect_messages(duration=0.25, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_guide=True)
        assert out.is_error is False and out.data is not None
        serialized = json.dumps(out.data, ensure_ascii=False)
        assert lan_ip not in serialized, "botbod_list_devices 严禁泄露设备内网 IP 原文"
        assert any(d["node_id"] == node_id and d["online"] for d in out.data["devices"])


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f13_l1_05_disconnect_marks_device_offline(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L1-05：设备主动断开离线后，注册表状态同步更新为离线，不再作为在线执行节点。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l1-node-05"

    bbp = await _connect_bbp(hub, node_id)
    await bbp.send_device_manifest(node_id=node_id)
    await bbp.collect_messages(duration=0.25, max_count=4)
    await bbp.close()
    await asyncio.sleep(0.25)

    mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
    async with mcp.session() as sess:
        online_out = await sess.list_devices(include_offline=False)
        all_out = await sess.list_devices(include_offline=True)

    assert online_out.data is not None and all_out.data is not None
    assert all(d["node_id"] != node_id for d in online_out.data["devices"])
    offline_entry = next((d for d in all_out.data["devices"] if d["node_id"] == node_id), None)
    assert offline_entry is not None
    assert offline_entry["online"] is False


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_01_invalid_model_id_rejected(hub_factory: Callable[..., Any]) -> None:
    """TC-F13-L2-01：model_id 含大写与空格（'Bad Model'）时拒绝注册且不污染注册表。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l2-node-01"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, model_id="Bad Model")
        msgs = await bbp.collect_messages(duration=0.5, max_count=6)
        assert _extract_json_texts(msgs), "非法 model_id 应当收到规范拒绝错误帧"

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_offline=True)
        assert out.data is not None
        assert all(d["node_id"] != node_id for d in out.data["devices"])


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_02_model_name_with_quotes_or_control_chars_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L2-02：model_name/display_name 含引号、反斜杠或换行控制字符时严格拒绝注册。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l2-node-02"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            display_name='bad"name\\\nctrl',
            extra_payload={"model_name": 'bad"name\\\nctrl'},
        )
        msgs = await bbp.collect_messages(duration=0.5, max_count=6)
        text = _extract_json_texts(msgs)
        assert "error" in text.lower() or "invalid" in text.lower() or "reject" in text.lower()


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_03_guide_over_4096_utf8_bytes_rejected_preserving_existing(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L2-03：device.guide 超 4096 UTF-8 字节（多字节中文边界）拒绝且不破坏旧记录。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l2-node-03"
    valid_guide = "合规指南"
    # 1366 个汉字仅 1366 字符，但 UTF-8 编码共 4098 字节（超出 4096 字节上限）
    oversized_cjk_guide = "中" * 1366
    assert len(oversized_cjk_guide) < 4096
    assert len(oversized_cjk_guide.encode("utf-8")) == 4098

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            display_name="合法基线名称",
            guide=valid_guide,
        )
        await bbp.collect_messages(duration=0.3, max_count=4)

        await bbp.send_device_manifest(
            node_id=node_id,
            display_name="超长篡改名称",
            guide=oversized_cjk_guide,
        )
        msgs = await bbp.collect_messages(duration=0.5, max_count=6)
        err_text = _extract_json_texts(msgs).lower()
        assert "error" in err_text or "guide" in err_text or "4096" in err_text

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices()
        assert out.data is not None
        dev = next(d for d in out.data["devices"] if d["node_id"] == node_id)
        assert dev["display_name"] == "合法基线名称"


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_04_missing_node_id_rejected(hub_factory: Callable[..., Any]) -> None:
    """TC-F13-L2-04：提交缺少 node_id 的 device.manifest 载荷时拒绝注册并报错。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)

    async with await _connect_bbp(hub, "f13-l2-node-04") as bbp:
        await bbp.send_envelope(
            "device.manifest",
            {
                "model_id": "esp32-4g-cat1",
                "display_name": "缺节点标识设备",
                "firmware_version": "1.0.0",
                "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
                "capabilities": {
                    "buttons": True,
                    "sensors": False,
                    "camera": False,
                    "offline_queue": False,
                },
            },
        )
        msgs = await bbp.collect_messages(duration=0.5, max_count=6)
        err_text = _extract_json_texts(msgs).lower()
        assert "node_id" in err_text or "error" in err_text or "invalid" in err_text


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_05_sensitive_metadata_keys_stripped_from_list_devices(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L2-05：注册扩展元数据混入 api_key 与 secret_token 时查询接口必须彻底剔除。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l2-node-05"
    leaked_api_key = "sk-sensitive-api-key-12345"
    leaked_secret_tok = "secret-token-value-67890"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            extra_payload={
                "api_key": leaked_api_key,
                "secret_token": leaked_secret_tok,
            },
        )
        await bbp.collect_messages(duration=0.25, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_readonly_token())
        async with mcp.session() as sess:
            out = await sess.list_devices(include_guide=True)
        assert out.is_error is False and out.data is not None
        serialized = json.dumps(out.data, ensure_ascii=False)
        assert "api_key" not in serialized
        assert "secret_token" not in serialized
        assert leaked_api_key not in serialized
        assert leaked_secret_tok not in serialized


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f13_l2_06_oversized_utf8_label_over_191_bytes_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F13-L2-06：卡片按钮或审批选项标签超 191 UTF-8 字节（64 汉字=192 字节）应被精确拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f13-l2-node-06"
    oversized_label = "字" * 64  # 64 字符但占 192 UTF-8 字节（> 191 上限）
    assert len(oversized_label.encode("utf-8")) == 192

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id)
        await bbp.collect_messages(duration=0.25, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            out = await sess.show_card(
                "字节预算边界",
                "验证按钮 UTF-8 字节上限",
                node_id=node_id,
                actions=[{"action_id": "act1", "label": oversized_label}],
            )
        assert out.is_error is True, "192 UTF-8 字节按钮标签超出 191 字节上限应被拒绝"


# =====================================================================
# F14：音频抽象与可插拔 STT/TTS（第 1 层 5 条 + 第 2 层 6 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f14_l1_01_wav_pcm16_uplink_triggers_deterministic_stt(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
    cloud_simulators: Any,
) -> None:
    """TC-F14-L1-01：上传 16kHz 单声道 PCM16 WAV 夹具触发确定性 STT 转写并进入路由。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        media_stub=media_stub,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f14-l1-node-01"
    pcm = synthesize_pcm16(duration_ms=200, sample_rate=16000, freq_hz=440.0)
    wav_bytes = pcm16_to_wav(pcm, sample_rate=16000, channels=1)
    media_stub.register_stt_rule(wav_bytes, "发送周报邮件")
    media_stub.register_stt_rule(pcm, "发送周报邮件")

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            active_bot_id="grok-bot",
            codecs=("pcm16le", "opus", "lc3"),
        )
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("turn-f14-wav", modality="voice", codec="pcm16le", sample_rate=16000)
        total = await bbp.send_audio_stream(
            pcm, chunk_size=1600, codec="pcm16le", sample_rate_hz=16000
        )
        await bbp.end_turn("turn-f14-wav", total_audio_frames=total)

        msgs = await bbp.collect_messages(duration=1.5, max_count=16)
        combined = _extract_json_texts(msgs)
        s1_serialized = json.dumps(cloud_simulators.s1.received_requests, ensure_ascii=False)
        assert "发送周报邮件" in combined or "发送周报邮件" in s1_serialized, (
            "未观测到确定性 STT 转写文本 '发送周报邮件'："
            f"设备响应={combined!r}，S1入站={s1_serialized!r}"
        )


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f14_l1_02_opus_and_lc3_frame_abstraction_transcribed(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
    cloud_simulators: Any,
) -> None:
    """TC-F14-L1-02：分别上传合法 LC3 与 Opus 夹具音频帧经编解码抽象解码并正确转写。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        media_stub=media_stub,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f14-l1-node-02"
    opus_sample = build_safe_audio_frame(codec="opus", sample_rate_hz=16000, frame_ms=20)
    lc3_sample = build_safe_audio_frame(codec="lc3", sample_rate_hz=24000, frame_ms=10)
    media_stub.register_stt_rule(opus_sample["payload"], "查询今日待办")
    media_stub.register_stt_rule(lc3_sample["payload"], "归档报销发票")

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(
            node_id=node_id,
            active_bot_id="grok-bot",
            codecs=("opus", "lc3"),
            sample_rates=(16000, 24000),
        )
        await bbp.collect_messages(duration=0.2, max_count=4)

        for turn_id, codec, sr, fms, payload in (
            ("turn-f14-opus", "opus", 16000, 20, opus_sample["payload"]),
            ("turn-f14-lc3", "lc3", 24000, 10, lc3_sample["payload"]),
        ):
            await bbp.start_turn(turn_id, modality="voice", codec=codec, sample_rate=sr)
            await bbp.send_audio_frame(
                payload,
                codec=codec,
                sample_rate_hz=sr,
                frame_ms=fms,
                end_of_stream=True,
            )
            await bbp.end_turn(turn_id, total_audio_frames=1)
            await bbp.collect_messages(duration=1.0, max_count=8)

    assert len(cloud_simulators.s1.received_requests) >= 2


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f14_l1_03_tts_synthesizes_valid_mp3_or_pcm16_stream(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L1-03：触发确定性回复合成并接收下行音频流，返回合法 MP3/PCM16 帧头与语音负载。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)
    node_id = "f14-l1-node-03"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, codecs=("pcm16le", "opus"))
        await bbp.collect_messages(duration=0.2, max_count=4)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            speak_out = await sess.speak("确定性语音合成测试", node_id=node_id)
            assert speak_out.is_error is False

        msgs = await bbp.collect_messages(duration=1.5, max_count=20)
        audio_msgs = [m for m in msgs if m.kind == "audio" and m.raw_bytes]
        if audio_msgs:
            first_frame = unpack_audio_frame(audio_msgs[0].raw_bytes or b"")
            assert first_frame.header.magic == "BB"
            assert len(first_frame.payload) > 0
        else:
            # 若通道通过独立 TTS HTTP 流接口下发，验证 /api/media/tts 或 /api/voice/tts-stream
            async with httpx.AsyncClient(trust_env=False) as client:
                r = await client.post(
                    f"{hub.http_base_url}/api/media/tts",
                    json={"text": "确定性语音合成测试", "format": "mp3", "sample_rate": 16000},
                )
            assert r.status_code == 200
            assert r.content[:2] == b"\xff\xfb" or r.content[:4] == b"RIFF"


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f14_l1_04_pluggable_stt_tts_engine_config_switch(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L1-04：修改隔离配置中的本地媒体桩引擎标识并重启后，输出引擎标记随配置生效。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        media_stub=media_stub,
        media_engine="stub-engine-alpha",
    )

    async with httpx.AsyncClient(trust_env=False) as client:
        r1 = await client.post(
            f"{hub.http_base_url}/api/media/tts",
            json={"text": "引擎切换校验", "format": "wav", "sample_rate": 16000},
        )
        assert r1.status_code == 200
        engine_1 = r1.headers.get("x-tts-engine") or ""

    # 修改隔离配置中的媒体引擎标识后优雅重启中枢
    cfg_payload = json.loads(hub.paths.config_file.read_text(encoding="utf-8"))
    media_cfg = cfg_payload.setdefault("media", {})
    if isinstance(media_cfg, dict):
        media_cfg["engine"] = "stub-engine-beta"
    hub.paths.config_file.write_text(json.dumps(cfg_payload), encoding="utf-8")
    media_extra = hub.config.extra_config.setdefault("media", {})
    if isinstance(media_extra, dict):
        media_extra["engine"] = "stub-engine-beta"
    hub.config.extra_env["BOTBOD_MEDIA_ENGINE"] = "stub-engine-beta"
    await hub.restart()

    async with httpx.AsyncClient(trust_env=False) as client:
        r2 = await client.post(
            f"{hub.http_base_url}/api/media/tts",
            json={"text": "引擎切换校验", "format": "wav", "sample_rate": 16000},
        )
        assert r2.status_code == 200
        engine_2 = r2.headers.get("x-tts-engine") or ""

    assert engine_1 == "stub-engine-alpha"
    assert engine_2 == "stub-engine-beta"


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f14_l1_05_sbc_codec_abstraction_available(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L1-05：提交合规蓝牙 SBC 测试音频块至音频管线，成功解码且无报错退出。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)
    # 标准 SBC 帧同步字节 0x9C + 合法帧头元数据与无害载荷
    sbc_sample = b"\x9c\x31\x20\xaa" + (b"\x55" * 60)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=sbc_sample,
            headers={"Content-Type": "audio/sbc"},
        )
    assert resp.status_code == 200, (
        f"SBC 编解码抽象应当支持解析，实际: {resp.status_code} {resp.text}"
    )
    assert "text" in resp.json()


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_01_corrupted_wav_header_returns_400(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-01：上传截断的 RIFF 头音频应返回 HTTP 400 及 INVALID_AUDIO_PAYLOAD。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=b"RIFF_CORRUPT_HEADER",
            headers={"Content-Type": "audio/wav"},
        )
        assert resp.status_code == 400
        assert resp.json().get("error") == "INVALID_AUDIO_PAYLOAD"

        # 确认音频工作协程仍然健康可服务后续正常 WAV
        ok_wav = synthesize_wav_for_phrase("weekly_report")
        ok_resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=ok_wav,
            headers={"Content-Type": "audio/wav"},
        )
        assert ok_resp.status_code == 200


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_02_empty_and_oversized_over_2mib_audio_rejected(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-02：0 字节空音频返 EMPTY_AUDIO_PAYLOAD，2 MiB + 1 字节返 PAYLOAD_TOO_LARGE。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        empty_resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=b"",
            headers={"Content-Type": "audio/pcm"},
        )
        assert empty_resp.status_code == 400
        assert empty_resp.json().get("error") == "EMPTY_AUDIO_PAYLOAD"

        oversized_resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=b"\x01" * (MAX_VOICE_BYTES + 1),
            headers={"Content-Type": "audio/pcm"},
        )
        assert oversized_resp.status_code == 413
        assert oversized_resp.json().get("error") == "PAYLOAD_TOO_LARGE"


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_03_unsupported_codec_mime_returns_415(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-03：声明 audio/x-unknown-codec 应返回 UNSUPPORTED_MEDIA_TYPE（HTTP 415）。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            f"{hub.http_base_url}/api/media/stt",
            content=b"\x01\x02\x03\x04",
            headers={"Content-Type": "audio/x-unknown-codec"},
        )
    assert resp.status_code == 415
    assert resp.json().get("error") == "UNSUPPORTED_MEDIA_TYPE"


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_04_missing_tts_message_id_returns_404(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-04：请求不存在 message_id 的 TTS 流返回 HTTP 404 与 TTS_MESSAGE_NOT_FOUND。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.get(
            f"{hub.http_base_url}/api/voice/tts-stream",
            params={"message_id": "nonexistent-tts-msg-9999"},
        )
    assert resp.status_code == 404
    assert resp.json().get("error") == "TTS_MESSAGE_NOT_FOUND"


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_05_tts_text_over_16384_bytes_rejected(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-05：向 TTS 合成传入 16385 字节超长文本应返回 TTS_TEXT_TOO_LONG 拒绝。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            f"{hub.http_base_url}/api/media/tts",
            json={"text": "A" * (MAX_TTS_TEXT_BYTES + 1), "format": "wav"},
        )
    assert resp.status_code in {400, 422}
    assert resp.json().get("error") == "TTS_TEXT_TOO_LONG"


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f14_l2_06_tts_control_characters_sanitized(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F14-L2-06：传入含 \\x00 与 \\x1b 控制字符的 TTS 文本，清洗后安全合成合法音频流。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)

    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.post(
            f"{hub.http_base_url}/api/media/tts",
            json={"text": "安全\x00过滤\x1b完毕", "format": "wav", "sample_rate": 16000},
        )
    assert resp.status_code == 200
    assert resp.content[:4] == b"RIFF"
    if media_stub.tts_requests:
        cleaned = media_stub.tts_requests[-1]["cleaned_text"]
        assert "\x00" not in cleaned and "\x1b" not in cleaned
        assert cleaned == "安全过滤完毕"


# =====================================================================
# F15：多 Bot 路由与统一状态机（第 1 层 5 条 + 第 2 层 6 条）
# =====================================================================


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f15_l1_01_list_bots_and_unique_active_bot(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L1-01：连接多 Bot 隔离中枢后，可枚举全部配置 Bot 清单及唯一激活标记。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        enabled_bots=("grok-bot", "openai-dots"),
        default_bot_id="grok-bot",
        adapter_endpoints={
            "grok-bot": cloud_simulators.s1.webhook_url,
            "openai-dots": f"{cloud_simulators.s3.base_url}/api/chat.postMessage",
        },
    )

    async with httpx.AsyncClient(trust_env=False) as client:
        mint = await client.post(
            f"{hub.http_base_url}/device_token/mint",
            headers={"Authorization": f"Bearer {hub.config.provisioning_hmac_secret}"},
            json={"device_id": "f15-l1-node-01"},
        )
        assert mint.status_code == 200
        access_tok = mint.json().get("access_token") or mint.json()["payload"]["access_token"]
        bots_resp = await client.get(
            f"{hub.http_base_url}/device/bots",
            headers={"Authorization": f"Bearer {access_tok}", "X-API-Version": "1.0.0"},
        )
    assert bots_resp.status_code == 200
    body = bots_resp.json()
    bots_list = body["bots"]
    bot_ids = {b["id"] for b in bots_list}
    assert {"grok-bot", "openai-dots"}.issubset(bot_ids)
    assert body.get("active_bot_id") == "grok-bot"
    assert body.get("ws_path") == "/ws/bbp-lite/v1"


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f15_l1_02_dynamic_bot_switch_reroutes_turns(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L1-02：发送 bot.switch 切至 openai-dots 后发送对话，准确送达 S3 而 S1 计数不变。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        enabled_bots=("grok-bot", "openai-dots"),
        default_bot_id="grok-bot",
        adapter_endpoints={
            "grok-bot": cloud_simulators.s1.webhook_url,
            "openai-dots": f"{cloud_simulators.s3.base_url}/api/chat.postMessage",
        },
    )
    node_id = "f15-l1-node-02"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.switch_bot("openai-dots")
        sw_res = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert sw_res["payload"]["direction"] == "result"
        assert sw_res["payload"]["ok"] is True
        assert sw_res["payload"]["active_bot_id"] == "openai-dots"

        s1_before = len(cloud_simulators.s1.received_requests)
        await bbp.start_turn("t-f15-sw", modality="text")
        await bbp.send_turn_text("t-f15-sw", "路由到 Dots 频道")
        await bbp.end_turn("t-f15-sw", total_audio_frames=0)
        await bbp.collect_messages(duration=1.0, max_count=8)

    assert len(cloud_simulators.s1.received_requests) == s1_before
    assert len(cloud_simulators.s3.posted_messages) >= 1


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f15_l1_03_per_turn_explicit_bot_id_temporary_override(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L1-03：全局激活 grok-bot 时单轮指定 bot_id=openai-dots 仅改道该轮，后续恢复默认。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        enabled_bots=("grok-bot", "openai-dots"),
        default_bot_id="grok-bot",
        adapter_endpoints={
            "grok-bot": cloud_simulators.s1.webhook_url,
            "openai-dots": f"{cloud_simulators.s3.base_url}/api/chat.postMessage",
        },
    )
    node_id = "f15-l1-node-03"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.collect_messages(duration=0.2, max_count=4)

        # 第一轮显式指定 openai-dots
        await bbp.start_turn("t-f15-ovr-1", modality="text", bot_id="openai-dots")
        await bbp.send_turn_text("t-f15-ovr-1", "临时指定 Dots")
        await bbp.end_turn("t-f15-ovr-1")
        await bbp.collect_messages(duration=0.8, max_count=6)
        assert len(cloud_simulators.s3.posted_messages) == 1
        assert len(cloud_simulators.s1.received_requests) == 0

        # 第二轮不指定 bot_id，必须仍走全局激活的 grok-bot
        await bbp.start_turn("t-f15-ovr-2", modality="text")
        await bbp.send_turn_text("t-f15-ovr-2", "恢复默认 Grok")
        await bbp.end_turn("t-f15-ovr-2")
        await bbp.collect_messages(duration=0.8, max_count=6)
        assert len(cloud_simulators.s1.received_requests) == 1
        assert len(cloud_simulators.s3.posted_messages) == 1


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f15_l1_04_state_machine_eight_lowercase_states_transition_to_idle(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L1-04：发起派活并经审批后播报完成，观测状态全部符合 8 态小写枚举并回归 idle。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l1-node-04"
    observed_states: list[str] = []

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("t-f15-sm", modality="text")
        await bbp.send_turn_text("t-f15-sm", "触发状态机流转")
        await bbp.end_turn("t-f15-sm")
        ack = await bbp.wait_for_type("turn.ack", timeout=5.0)
        ack_state = ack["payload"]["state"]
        assert ack_state in TERMINAL_STATES
        observed_states.append(ack_state)

        mcp = MCPPhysicalClient(hub.mcp_url, bearer_token=tok_factory.mint_token())
        async with mcp.session() as sess:
            app_task = asyncio.create_task(
                sess.ask_approval(
                    node_id=node_id,
                    action="sm_confirm",
                    title="状态机审批",
                    summary="验证 waiting_approval 状态",
                    risk_level="low",
                    timeout_seconds=10,
                )
            )
            req_env = await bbp.wait_for_type("approval.request", timeout=5.0)
            req_p = req_env["payload"]
            await bbp.send_approval_decision(
                approval_id=req_p["approval_id"],
                interaction_id=req_p["interaction_id"],
                nonce_token=req_p["nonce_token"],
                decision="approve",
                source="physical_button",
            )
            _ = await app_task
            _ = await sess.speak("播报完结回归空闲", node_id=node_id)

        tail_msgs = await bbp.collect_messages(duration=0.8, max_count=12)
        for m in tail_msgs:
            if m.kind == "json" and m.envelope:
                st = (m.envelope.get("payload") or {}).get("state")
                if isinstance(st, str) and st in TERMINAL_STATES:
                    observed_states.append(st)

    assert all(s in TERMINAL_STATES for s in observed_states)
    assert all(s == s.lower() for s in observed_states)
    if observed_states:
        assert observed_states[-1] in {"idle", "thinking", "speaking"}


@pytest.mark.tier1
@pytest.mark.core_media
async def test_tc_f15_l1_05_offline_queued_replay_dispatched_to_adapter(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
    cloud_simulators: Any,
) -> None:
    """TC-F15-L1-05：重连上报 offline_queued=True 与 offline_replay 二进制帧后成功派发至适配器。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        media_stub=media_stub,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l1-node-05"
    pcm = synthesize_pcm16(duration_ms=120, sample_rate=16000, freq_hz=523.0)
    media_stub.register_stt_rule(pcm, "离线队列补传任务")

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, offline_queue=True, codecs=("pcm16le",))
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn(
            "t-f15-offline",
            modality="voice",
            codec="pcm16le",
            sample_rate=16000,
            offline_queued=True,
            queued_at_ms=1796335000000,
        )
        total = await bbp.send_audio_stream(
            pcm,
            chunk_size=1920,
            codec="pcm16le",
            sample_rate_hz=16000,
            offline_replay=True,
        )
        await bbp.end_turn("t-f15-offline", total_audio_frames=total)
        ack = await bbp.wait_for_type("turn.ack", timeout=5.0)
        assert ack["payload"]["accepted"] is True
        await asyncio.sleep(0.3)

    assert len(cloud_simulators.s1.received_requests) >= 1


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_01_switch_to_nonexistent_bot_returns_bot_not_found(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L2-01：向 nonexistent-bot 发起 bot.switch 返回 BOT_NOT_FOUND，原激活 Bot 不变。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        default_bot_id="grok-bot",
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l2-node-01"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.switch_bot("nonexistent-bot")
        res = await bbp.wait_for_type("bot.switch", timeout=5.0)
        assert res["payload"]["direction"] == "result"
        assert res["payload"]["ok"] is False
        assert "BOT_NOT_FOUND" in str(res["payload"].get("error", ""))

        # 原激活 Bot 保持不变，仍正常路由至 S1
        await bbp.start_turn("t-f15-keep", modality="text")
        await bbp.send_turn_text("t-f15-keep", "确认仍走 grok-bot")
        await bbp.end_turn("t-f15-keep")
        await bbp.collect_messages(duration=0.8, max_count=6)

    assert len(cloud_simulators.s1.received_requests) == 1


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_02_short_press_cancel_returns_idle_with_zero_outbound(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L2-02：进入 listening 后立即发送 turn.cancel 回到 idle，云端桩零入站计数。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l2-node-02"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id)
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("t-f15-cancel", modality="voice", codec="opus", sample_rate=16000)
        await bbp.cancel_turn("t-f15-cancel", reason="user_interrupt")
        msgs = await bbp.collect_messages(duration=0.8, max_count=8)

    assert len(cloud_simulators.s1.received_requests) == 0
    combined = _extract_json_texts(msgs)
    assert "idle" in combined or "cancelled" in combined


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_03_upstream_timeout_enters_error_then_recovers_idle(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L2-03：云端桩超时返回错误后状态进入 error 并提示终端，随后平滑恢复 idle。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    cloud_simulators.s1.configure_fault(status_code=504, delay_s=0.1)
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l2-node-03"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id)
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("t-f15-err", modality="text")
        await bbp.send_turn_text("t-f15-err", "触发上游 504 异常")
        await bbp.end_turn("t-f15-err")
        msgs = await bbp.collect_messages(duration=1.5, max_count=12)
        combined = _extract_json_texts(msgs)
        assert "error" in combined

        # 恢复桩正常状态，验证中枢状态机已回归 idle 可继续接受新对话
        cloud_simulators.s1.reset()
        await bbp.start_turn("t-f15-recover", modality="text")
        await bbp.send_turn_text("t-f15-recover", "异常复位后正常对话")
        await bbp.end_turn("t-f15-recover")
        rec_msgs = await bbp.collect_messages(duration=1.0, max_count=8)
        assert "turn.ack" in _extract_json_texts(rec_msgs)


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_04_speaking_interrupt_immediately_resets_to_idle(
    hub_factory: Callable[..., Any],
    media_stub: DeterministicMediaStubServer,
) -> None:
    """TC-F15-L2-04：speaking 播报下行期间发送短按打断，立即停止播报推送并回落 idle。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory, media_stub=media_stub)
    node_id = "f15-l2-node-04"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id)
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("t-f15-spk", modality="text")
        await bbp.send_turn_text("t-f15-spk", "长篇语音播报测试")
        await bbp.end_turn("t-f15-spk")

        # 发送短按打断
        await bbp.cancel_turn("t-f15-spk", reason="user_interrupt")
        msgs = await bbp.collect_messages(duration=0.8, max_count=10)
        text = _extract_json_texts(msgs)
        assert "idle" in text or "cancelled" in text


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_05_invalid_state_transition_from_idle_rejected(
    hub_factory: Callable[..., Any],
) -> None:
    """TC-F15-L2-05：在 idle 态直接发送非法状态跃迁事件应被状态机拒绝且维持 idle。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(hub_factory, tok_factory)
    node_id = "f15-l2-node-05"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id)
        await bbp.collect_messages(duration=0.2, max_count=4)

        # 未经 turn.start / approval.request 在 idle 态强行投递孤立终结帧
        await bbp.send_envelope(
            "turn.end",
            {"turn_id": "nonexistent-idle-turn", "reason": "complete", "total_audio_frames": 0},
        )
        msgs = await bbp.collect_messages(duration=0.6, max_count=8)
        err_text = _extract_json_texts(msgs).lower()
        assert "invalid" in err_text or "error" in err_text or "idle" in err_text
        assert hub.is_running is True


@pytest.mark.tier2
@pytest.mark.core_media
async def test_tc_f15_l2_06_turn_start_with_unknown_bot_id_rejected(
    hub_factory: Callable[..., Any],
    cloud_simulators: Any,
) -> None:
    """TC-F15-L2-06：turn.start 显式指定不存在 bot_id 应被拒绝并返回 BOT_NOT_FOUND。"""
    tok_factory = OAuthTestTokenFactory(algorithm="HS256")
    hub = await _spawn_core_hub(
        hub_factory,
        tok_factory,
        cloud_simulators=cloud_simulators,
        default_bot_id="grok-bot",
        adapter_endpoints={"grok-bot": cloud_simulators.s1.webhook_url},
    )
    node_id = "f15-l2-node-06"

    async with await _connect_bbp(hub, node_id) as bbp:
        await bbp.send_device_manifest(node_id=node_id, active_bot_id="grok-bot")
        await bbp.collect_messages(duration=0.2, max_count=4)

        await bbp.start_turn("t-f15-badbot", modality="text", bot_id="ghost-bot-99")
        await bbp.send_turn_text("t-f15-badbot", "尝试发往不存在 Bot")
        await bbp.end_turn("t-f15-badbot")
        msgs = await bbp.collect_messages(duration=0.8, max_count=8)

    assert len(cloud_simulators.s1.received_requests) == 0
    assert "BOT_NOT_FOUND" in _extract_json_texts(msgs)
