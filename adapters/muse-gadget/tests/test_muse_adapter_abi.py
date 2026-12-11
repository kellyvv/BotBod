"""MuseGadgetAdapter 六大 ABI 端到端集成测试。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from _muse_test_harness import LocalMuseNoiseServer, make_mock_account_http_client
from botbod_adapter_muse_gadget.adapter import MuseGadgetAdapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    CancelFinalState,
    EventType,
    MediaItem,
    MediaKind,
    OriginWidget,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
)
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(encoding="utf-8")
)
EVENT_VALIDATOR = jsonschema.Draft202012Validator(EVENTS_SCHEMA)


def _assert_all_events_valid(events: list[OutboundEvent]) -> None:
    for ev in events:
        EVENT_VALIDATOR.validate(ev.to_abi_dict())


def test_plugin_loader_respects_companion_sdk_no_autoload_and_loads_when_explicit(
    tmp_path: Path,
) -> None:
    """maturity=companion-sdk 未显式启用时绝不自动加载；显式启用后经能力门控代理正常加载。"""
    try:
        from botbod_hub.config import HubConfig
        from botbod_hub.core.plugin_loader import PluginLoader
    except ImportError as exc:  # pragma: no cover - 仅独立适配器 CI 未安装 hub 依赖时跳过
        pytest.skip(f"当前独立适配器环境未安装 botbod_hub 依赖: {exc}")

    adapters_dir = REPO_ROOT / "adapters"
    cfg_default = HubConfig(plugins_dir=adapters_dir)
    loader_default = PluginLoader(cfg_default)
    res_default = loader_default.discover_and_load()
    assert "muse-gadget" not in res_default.loaded

    cfg_explicit = HubConfig(
        plugins_dir=adapters_dir,
        extra_sections={
            "bots": {"enabled_bots": ["muse-gadget"]},
            "adapters": {
                "muse-gadget": {
                    "node_id": "homelink-aa0011",
                    "credentials_state_path": str(tmp_path / "loader_creds.json"),
                }
            },
        },
    )
    loader_explicit = PluginLoader(cfg_explicit)
    res_explicit = loader_explicit.discover_and_load()
    assert "muse-gadget" in res_explicit.loaded
    rec = res_explicit.loaded["muse-gadget"]
    assert rec.manifest.maturity.value == "companion-sdk"
    assert rec.manifest.capabilities.realtime_voice is True


@pytest.mark.asyncio
async def test_p0_voice_mode_ordering_and_tts_fallback_prevent_double_speech(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """P0 原声模式严格顺序：text_delta(final=True) -> tts_audio -> task_done，含 404 回退。"""
    fake_mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" * 200)
    muse_noise_server.tts_primary_404 = True
    muse_noise_server.voice_mp3_by_id["reply-voice-1"] = fake_mp3

    async def _auto_reply(
        _req: dict[str, Any], user_msg_id: str, srv: LocalMuseNoiseServer
    ) -> None:
        await srv.push_subscribe_event(
            "delta.text_append",
            {"id": "reply-voice-1", "parent_message_id": user_msg_id, "text": "今天上海"},
        )
        await srv.push_subscribe_event(
            "delta.text_append",
            {"id": "reply-voice-1", "parent_message_id": user_msg_id, "text": "晴朗 22 度。"},
        )
        await srv.push_subscribe_event(
            "delta.message_done",
            {
                "id": "reply-voice-1",
                "parent_message_id": user_msg_id,
                "display_text": "今天上海晴朗 22 度。",
            },
        )

    muse_noise_server.auto_reply_fn = _auto_reply
    http = make_mock_account_http_client(valid_access_tokens={"acc_v1"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_v1",
            "refresh_token": "hatch_refresh:ref_v1",
            "node_id": "homelink-123456",
            "voice_replies_enabled": True,
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "voice.json"),
        },
        http_client=http,
    )
    sink = AsyncQueueEventSink()
    try:
        await adapter.subscribe_events(sink)
        ack = await adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-v1",
                node_id="esp32-desk-1",
                bot_id="muse-gadget",
                session_id="sess-v1",
                modality=TurnModality.TEXT,
                text="今天上海天气怎么样",
            )
        )
        assert ack.accepted is True

        events: list[OutboundEvent] = []
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            events.append(ev)
            if ev.event_type == EventType.TASK_DONE:
                break

        _assert_all_events_valid(events)
        # P1：原声模式实时流式推送字幕且全量带 suppress_auto_tts=True，兼得实时字幕与原声零双播
        text_events = [e for e in events if e.event_type == EventType.TEXT_DELTA]
        assert len(text_events) >= 2
        assert text_events[0].to_abi_dict()["payload"]["final"] is False
        assert text_events[-1].to_abi_dict()["payload"]["final"] is True
        assert all(
            e.to_abi_dict()["payload"].get("suppress_auto_tts") is True for e in text_events
        )
        full_text = "".join(e.to_abi_dict()["payload"]["text"] for e in text_events)
        assert full_text == "今天上海晴朗 22 度。"

        # 校验严格顺序：终态 text_delta < tts_audio < task_done，且四标识一致
        idx_text = max(i for i, e in enumerate(events) if e.event_type == EventType.TEXT_DELTA)
        idx_tts = next(i for i, e in enumerate(events) if e.event_type == EventType.TTS_AUDIO)
        idx_done = next(i for i, e in enumerate(events) if e.event_type == EventType.TASK_DONE)
        assert idx_text < idx_tts < idx_done
        for e in (events[idx_text], events[idx_tts], events[idx_done]):
            assert e.node_id == "esp32-desk-1"
            assert e.bot_id == "muse-gadget"
            assert e.task_id == ack.task_id
            assert e.session_id == "sess-v1"

        # 确认发生了 /api/voice/tts-stream 404 回退 /voice/tts-stream
        assert any(
            p.startswith("/api/voice/tts-stream") for p in muse_noise_server.received_get_paths
        )
        assert any(p.startswith("/voice/tts-stream") for p in muse_noise_server.received_get_paths)
    finally:
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_options_approval_origin_widget_and_wav_jpeg_upload_and_cancel(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """验证 2 选项审批回传、origin_widget、WAV/JPEG 上行、cancel_task 与能力拒绝。"""
    # 准备测试媒体（裸 PCM 与 PNG 转 JPEG）
    raw_pcm = b"\x00\x01" * 1600
    pcm_sha = hashlib.sha256(raw_pcm).hexdigest()

    png_buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=(20, 140, 220)).save(png_buf, format="PNG")
    raw_png = png_buf.getvalue()
    png_sha = hashlib.sha256(raw_png).hexdigest()

    blobs = {pcm_sha: raw_pcm, png_sha: raw_png}

    def _media_resolver(item: MediaItem) -> bytes:
        return blobs[item.sha256]

    async def _reply_with_options(
        req: dict[str, Any], user_msg_id: str, srv: LocalMuseNoiseServer
    ) -> None:
        if req.get("message") == "hold-for-cancel":
            return
        if req.get("message") == "方案A":
            await srv.push_subscribe_event(
                "delta.text_append",
                {
                    "id": f"r-{user_msg_id}",
                    "parent_message_id": user_msg_id,
                    "text": "已为您执行",
                },
            )
            await srv.push_subscribe_event(
                "delta.text_append",
                {
                    "id": f"r-{user_msg_id}",
                    "parent_message_id": user_msg_id,
                    "text": "方案A。",
                },
            )
            await srv.push_subscribe_event(
                "delta.message_done",
                {
                    "id": f"r-{user_msg_id}",
                    "parent_message_id": user_msg_id,
                    "display_text": "已为您执行方案A。",
                },
            )
            return
        if req.get("message") == "请给我四个方案":
            await srv.push_subscribe_event(
                "delta.message_done",
                {
                    "id": f"r-{user_msg_id}",
                    "parent_message_id": user_msg_id,
                    "display_text": "请从四个方案中选择",
                    "widgets": [
                        {
                            "kind": "option",
                            "widget_id": "opt-w-4",
                            "data": {"options": ["方案一", "方案二", "方案三", "方案四"]},
                        }
                    ],
                },
            )
            return
        if req.get("message") == "方案三":
            await srv.push_subscribe_event(
                "delta.message_done",
                {
                    "id": f"r-{user_msg_id}",
                    "parent_message_id": user_msg_id,
                    "display_text": "已按方案三执行。",
                },
            )
            return
        await srv.push_subscribe_event(
            "delta.message_done",
            {
                "id": f"r-{user_msg_id}",
                "parent_message_id": user_msg_id,
                "display_text": "请选择方案",
                "widgets": [
                    {
                        "kind": "option",
                        "widget_id": "opt-w-1",
                        "data": {"options": ["方案A", "方案B"]},
                    }
                ],
            },
        )

    muse_noise_server.auto_reply_fn = _reply_with_options
    http = make_mock_account_http_client(valid_access_tokens={"acc_m1"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_m1",
            "refresh_token": "hatch_refresh:ref_m1",
            "node_id": "homelink-223344",
            "voice_replies_enabled": False,
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "abi.json"),
        },
        media_resolver=_media_resolver,
        http_client=http,
        proactive_grace_s=0.0,
    )
    sink = AsyncQueueEventSink()
    try:
        # 1. P2 open_voice_stream 对非 pcm16le 编码精确抛出 INVALID_TURN_CONTEXT
        with pytest.raises(AdapterError) as exc_info:
            await adapter.open_voice_stream(
                VoiceSessionInput(
                    session_id="vs-1",
                    node_id="esp32-1",
                    sample_rate=24000,
                    channels=1,
                    codec=VoiceCodec.OPUS,
                )
            )
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

        await adapter.subscribe_events(sink)

        # 2. 文本 + origin_widget 回传 metadata.message_origin
        origin_iid = str(uuid.uuid4())
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-origin",
                node_id="esp32-1",
                bot_id="muse-gadget",
                session_id="s-1",
                modality=TurnModality.TEXT,
                text="请给我两个方案",
                origin_widget=OriginWidget(
                    widget_id="w-orig",
                    interaction_id=origin_iid,
                    option_index=0,
                    message_id="m-orig",
                ),
            )
        )
        seen_events: list[OutboundEvent] = []
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            seen_events.append(ev)
            if ev.event_type == EventType.TASK_DONE:
                break
        _assert_all_events_valid(seen_events)
        # 严格校验确定顺序：text_delta < approval_prompt < task_done（无需 sleep 捞迟到事件）
        idx_text = next(
            i for i, e in enumerate(seen_events) if e.event_type == EventType.TEXT_DELTA
        )
        idx_ap = next(
            i for i, e in enumerate(seen_events) if e.event_type == EventType.APPROVAL_PROMPT
        )
        idx_done = next(i for i, e in enumerate(seen_events) if e.event_type == EventType.TASK_DONE)
        assert idx_text < idx_ap < idx_done
        approval_ev = seen_events[idx_ap]

        first_req = muse_noise_server.received_chat_requests[0]
        assert first_req["metadata"]["message_origin"] == {
            "kind": "options_widget",
            "widget_id": "w-orig",
            "message_id": "m-orig",
            "option_index": 0,
            "interaction_id": origin_iid,
        }

        # 2b. 正常对话完成后，验证无 parent_message_id 的主动外推提醒绝不被吞没
        await muse_noise_server.push_subscribe_event(
            "message.assistant",
            {"message_id": "proactive-after-turn-1", "display_text": "提醒：会议 5 分钟后开始"},
        )
        proactive_events: list[OutboundEvent] = []
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            proactive_events.append(ev)
            if ev.event_type == EventType.TASK_DONE:
                break
        assert any(
            e.event_type == EventType.TEXT_DELTA
            and "会议 5 分钟后开始" in e.to_abi_dict()["payload"]["text"]
            for e in proactive_events
        )

        # 3. 验证 2 选项 approval_prompt 均为标准 UUIDv4，submit_approval 回发并完整收到云端回复
        ap = approval_ev.to_abi_dict()["payload"]
        assert uuid.UUID(ap["approval_id"]).version == 4
        assert uuid.UUID(ap["interaction_id"]).version == 4
        ack_ap = await adapter.submit_approval(
            ap["approval_id"],
            ApprovalDecisionInput(
                approval_id=ap["approval_id"],
                interaction_id=ap["interaction_id"],
                decision=ApprovalDecisionValue.APPROVE,
                nonce_token="n" * 32,
                source=ApprovalSource.TOUCH_WIDGET,
            ),
        )
        assert ack_ap.accepted is True
        opt_reply_events: list[OutboundEvent] = []
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            opt_reply_events.append(ev)
            if ev.event_type == EventType.TASK_DONE:
                break
        _assert_all_events_valid(opt_reply_events)
        # 流式增量推送完成后，终态 text_delta 仅发空串防固件重复拼字，完整全文落在 summary_text
        opt_deltas = [
            e.to_abi_dict()["payload"]
            for e in opt_reply_events
            if e.event_type == EventType.TEXT_DELTA
        ]
        assert "".join(d["text"] for d in opt_deltas) == "已为您执行方案A。"
        assert opt_deltas[-1]["final"] is True
        assert opt_deltas[-1]["text"] == ""
        assert opt_reply_events[-1].to_abi_dict()["payload"]["summary_text"] == "已为您执行方案A。"
        opt_req = muse_noise_server.received_chat_requests[-1]
        assert opt_req["message"] == "方案A"
        assert opt_req["metadata"]["message_origin"]["widget_id"] == "opt-w-1"
        assert opt_req["metadata"]["message_origin"]["option_index"] == 0

        # 3b. P1：4 选项全部走 approval_prompt，经 selected_option_index=2 无损回传选项三
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-opt4",
                node_id="esp32-1",
                bot_id="muse-gadget",
                session_id="s-1",
                modality=TurnModality.TEXT,
                text="请给我四个方案",
            )
        )
        opt4_events: list[OutboundEvent] = []
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            opt4_events.append(ev)
            if ev.event_type == EventType.TASK_DONE:
                break
        _assert_all_events_valid(opt4_events)
        ap4_ev = next(e for e in opt4_events if e.event_type == EventType.APPROVAL_PROMPT)
        ap4 = ap4_ev.to_abi_dict()["payload"]
        assert ap4["options"] == ["方案一", "方案二", "方案三", "方案四"]
        ack_ap4 = await adapter.submit_approval(
            ap4["approval_id"],
            ApprovalDecisionInput(
                approval_id=ap4["approval_id"],
                interaction_id=ap4["interaction_id"],
                decision=ApprovalDecisionValue.APPROVE,
                nonce_token="m" * 32,
                source=ApprovalSource.TOUCH_WIDGET,
                selected_option_index=2,
                selected_option_label="方案三",
            ),
        )
        assert ack_ap4.accepted is True
        while (await asyncio.wait_for(sink.get(), timeout=4.0)).event_type != EventType.TASK_DONE:
            pass
        opt4_req = muse_noise_server.received_chat_requests[-1]
        assert opt4_req["message"] == "方案三"
        assert opt4_req["metadata"]["message_origin"]["widget_id"] == "opt-w-4"
        assert opt4_req["metadata"]["message_origin"]["option_index"] == 2

        # 4. 语音留言（PCM 自动封装 WAV）与图片问答（PNG 自动转合规 JPEG）
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-wav",
                node_id="esp32-1",
                bot_id="muse-gadget",
                session_id="s-1",
                modality=TurnModality.VOICE,
                audio_ref=MediaItem(
                    kind=MediaKind.AUDIO,
                    mime_type="audio/pcm",
                    byte_length=len(raw_pcm),
                    sha256=pcm_sha,
                ),
            )
        )
        while (await asyncio.wait_for(sink.get(), timeout=4.0)).event_type != EventType.TASK_DONE:
            pass
        wav_req = muse_noise_server.received_chat_requests[-1]
        assert wav_req["items"][0]["mime_type"] == "audio/wav"

        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-img",
                node_id="esp32-1",
                bot_id="muse-gadget",
                session_id="s-1",
                modality=TurnModality.IMAGE,
                text="这是什么颜色",
                media_items=[
                    MediaItem(
                        kind=MediaKind.IMAGE,
                        mime_type="image/png",
                        byte_length=len(raw_png),
                        sha256=png_sha,
                    )
                ],
            )
        )
        while (await asyncio.wait_for(sink.get(), timeout=4.0)).event_type != EventType.TASK_DONE:
            pass
        img_req = muse_noise_server.received_chat_requests[-1]
        assert img_req["items"][0]["mime_type"] == "image/jpeg"

        # 5. cancel_task 原子抢占终态发 Reset 且绝不双发 task_done
        sink.drain()
        cancel_ack_dispatch = await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-cancel",
                node_id="esp32-1",
                bot_id="muse-gadget",
                session_id="s-cancel",
                modality=TurnModality.TEXT,
                text="hold-for-cancel",
            )
        )
        await asyncio.sleep(0.15)
        cancel_res = await adapter.cancel_task(cancel_ack_dispatch.task_id)
        assert cancel_res.cancelled is True
        assert cancel_res.final_state == CancelFinalState.CANCELLED

        # 再次取消已终结任务返回 ALREADY_FINISHED
        cancel_again = await adapter.cancel_task(cancel_ack_dispatch.task_id)
        assert cancel_again.cancelled is False
        assert cancel_again.final_state == CancelFinalState.ALREADY_FINISHED

        await asyncio.sleep(0.05)
        post_events = sink.drain()
        done_for_cancel = [
            e
            for e in post_events
            if e.event_type == EventType.TASK_DONE and e.task_id == cancel_ack_dispatch.task_id
        ]
        assert len(done_for_cancel) == 1
        assert (
            done_for_cancel[0].to_abi_dict()["payload"]["final_state"]
            == TaskDoneFinalState.CANCELLED.value
        )
    finally:
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_end_to_end_southbound_bbp_lite_hub_core_northbound_muse_bridge(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纵贯全链路实测：BBP-Lite 网关 <-> HubCore(零特判) <-> MuseGadgetAdapter <-> Noise 云端。"""
    import time

    try:
        from botbod_hub.config import load_config
        from botbod_hub.core import HubCore
        from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
        from botbod_hub.media import providers as media_providers
        from botbod_hub.media.bbp_audio import parse_bbp_audio_frame
    except ImportError as exc:  # pragma: no cover - 仅独立适配器 CI 未安装 hub 依赖时跳过
        pytest.skip(f"当前独立适配器环境未安装 botbod_hub 依赖: {exc}")

    # 构造 > 24 KiB 的多片 MP3（覆盖 _TTS_CHUNK_BYTES=24KiB 切分与网关聚合真解码路径）
    fake_mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\x12\x34\x56\x78" * 7000)
    assert len(fake_mp3) > 24 * 1024
    expected_pcm = b"\x33\x44" * 160
    muse_noise_server.voice_mp3_by_id["e2e-reply-1"] = fake_mp3

    async def _e2e_reply(
        _req: dict[str, Any], user_msg_id: str, srv: LocalMuseNoiseServer
    ) -> None:
        # 故意推送带句号的流式分片：若缺失 suppress_auto_tts=True，HubCore 会立即抢跑本地 TTS 双播
        await srv.push_subscribe_event(
            "delta.text_append",
            {
                "id": "e2e-reply-1",
                "parent_message_id": user_msg_id,
                "text": "南北向已",
            },
        )
        await srv.push_subscribe_event(
            "delta.text_append",
            {
                "id": "e2e-reply-1",
                "parent_message_id": user_msg_id,
                "text": "完全打通。",
            },
        )
        await srv.push_subscribe_event(
            "delta.message_done",
            {
                "id": "e2e-reply-1",
                "parent_message_id": user_msg_id,
                "display_text": "南北向已完全打通。",
            },
        )

    muse_noise_server.auto_reply_fn = _e2e_reply
    ffmpeg_calls: list[bytes] = []

    async def _fake_ffmpeg(
        raw_audio: bytes,
        *,
        input_format: str = "mp3",
        sample_rate_hz: int = 16000,
        channels: int = 1,
    ) -> bytes:
        del input_format, sample_rate_hz, channels
        ffmpeg_calls.append(raw_audio)
        return expected_pcm

    monkeypatch.setattr(media_providers, "find_ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media_providers, "decode_audio_with_ffmpeg", _fake_ffmpeg)

    empty_plugins = tmp_path / "empty_plugins"
    empty_plugins.mkdir(parents=True, exist_ok=True)
    hub_cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.sqlite3",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": empty_plugins,
            "media_stub_mode": "deterministic",
            "provisioning_hmac_secret": "test-e2e-secret-01",
        },
    )
    core = HubCore(hub_cfg)

    http = make_mock_account_http_client(valid_access_tokens={"acc_e2e"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_e2e",
            "refresh_token": "hatch_refresh:ref_e2e",
            "node_id": "homelink-e2e001",
            "voice_replies_enabled": True,
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "e2e_creds.json"),
        },
        http_client=http,
    )

    sent_json_frames: list[dict[str, Any]] = []
    sent_audio_frames: list[bytes] = []
    seq_counter = 0

    def _next_seq() -> int:
        nonlocal seq_counter
        val = seq_counter
        seq_counter += 1
        return val

    async def _send_json(frame: dict[str, Any]) -> None:
        sent_json_frames.append(frame)

    async def _send_bytes(raw: bytes) -> None:
        sent_audio_frames.append(raw)

    async def _on_registered(_node_id: str) -> None:
        return None

    core.router.register_adapter("muse-gadget", adapter, make_default=True)
    await core.startup()
    try:
        await asyncio.wait_for(muse_noise_server.register_received_event.wait(), timeout=3.0)

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="esp32-e2e-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_registered,
        )
        sub = core.subscribe_events(node_id="esp32-e2e-01")

        async def _pump_outbound() -> None:
            async for ev in sub:
                await translator.handle_outbound_event(ev)

        pump_task = asyncio.create_task(_pump_outbound())
        try:
            # 1. 物理设备以唯一南向协议 BBP-Lite 注册上线并绑定 muse-gadget
            await translator.handle_inbound_envelope(
                {
                    "version": "1.0",
                    "type": "device.manifest",
                    "id": "cli-manifest-01",
                    "ts": int(time.time() * 1000),
                    "seq": 1,
                    "payload": {
                        "node_id": "esp32-e2e-01",
                        "model_id": "waveshare-s3-175c",
                        "display_name": "微雪 1.75C",
                        "firmware_version": "0.2.0",
                        "audio": {
                            "codecs": ["pcm16le"],
                            "sample_rates": [16000],
                            "frame_ms": 20,
                        },
                        "capabilities": {
                            "buttons": True,
                            "sensors": True,
                            "camera": False,
                            "offline_queue": False,
                        },
                        "active_bot_id": "muse-gadget",
                    },
                }
            )

            # 2. 从南向 BBP-Lite 协议最外沿发 turn.start -> turn.text -> turn.end
            now_ms = int(time.time() * 1000)
            await translator.handle_inbound_envelope(
                {
                    "version": "1.0",
                    "type": "turn.start",
                    "id": "cli-turn-start-01",
                    "ts": now_ms,
                    "seq": 2,
                    "payload": {
                        "turn_id": "turn-e2e-01",
                        "bot_id": "muse-gadget",
                        "modality": "text",
                    },
                }
            )
            await translator.handle_inbound_envelope(
                {
                    "version": "1.0",
                    "type": "turn.text",
                    "id": "cli-turn-text-01",
                    "ts": now_ms + 5,
                    "seq": 3,
                    "payload": {
                        "turn_id": "turn-e2e-01",
                        "role": "user",
                        "text": "测试南北向联调",
                    },
                }
            )
            await translator.handle_inbound_envelope(
                {
                    "version": "1.0",
                    "type": "turn.end",
                    "id": "cli-turn-end-01",
                    "ts": now_ms + 10,
                    "seq": 4,
                    "payload": {
                        "turn_id": "turn-e2e-01",
                        "reason": "complete",
                        "total_audio_frames": 0,
                    },
                }
            )
            for _ in range(60):
                if any(f.get("type") == "turn.done" for f in sent_json_frames):
                    break
                await asyncio.sleep(0.05)

            delta_texts = [
                f.get("payload", {}).get("text_delta", "")
                for f in sent_json_frames
                if f.get("type") == "turn.delta"
            ]
            assert "".join(delta_texts) == "南北向已完全打通。", (
                f"未收到完整流式 turn.delta，实际下行帧: {sent_json_frames}"
            )
            assert any(f.get("type") == "turn.done" for f in sent_json_frames)
            assert len(ffmpeg_calls) == 1
            assert ffmpeg_calls[0] == fake_mp3
            # 确认中枢未因流式句号抢跑本地 TTS，下行音频严格仅有一帧 MUSE 原声解码 PCM
            assert len(sent_audio_frames) == 1
            parsed_audio = parse_bbp_audio_frame(sent_audio_frames[0])
            assert parsed_audio.header.codec == "pcm16le"
            assert parsed_audio.payload == expected_pcm

            # 3. 北向发起 link.invoke(display.show_weather)，过策略引擎发 ui.card 并回传回执
            muse_noise_server.link_result_event.clear()
            await muse_noise_server.push_control_message(
                {
                    "method": "link.invoke",
                    "id": "e2e-weather-1",
                    "command": "display.show_weather",
                    "params": {"condition": "Sunny", "temperature": 25, "location": "Beijing"},
                }
            )
            await asyncio.wait_for(muse_noise_server.link_result_event.wait(), timeout=4.0)
            assert any(
                f.get("type") == "ui.card"
                and "Beijing天气" in f.get("payload", {}).get("title", "")
                for f in sent_json_frames
            )
            res_map = {r["id"]: r for r in muse_noise_server.received_link_results}
            assert res_map["e2e-weather-1"]["ok"] is True
            assert core.ledger.verify().passed is True
        finally:
            sub.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
    finally:
        await core.shutdown()
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_multi_option_deny_fail_closed_does_not_dispatch_rejected_choice(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """验证 3~8 选项卡片收到 DENY（即使带 selected_option_index）按故障闭锁不发误选请求。"""

    async def _reply_4_options(
        _req: dict[str, Any], user_msg_id: str, srv: LocalMuseNoiseServer
    ) -> None:
        await srv.push_subscribe_event(
            "delta.message_done",
            {
                "id": f"r-{user_msg_id}",
                "parent_message_id": user_msg_id,
                "display_text": "请选择方案",
                "widgets": [
                    {
                        "kind": "option",
                        "widget_id": "opt-w-deny",
                        "data": {"options": ["一", "二", "三", "四"]},
                    }
                ],
            },
        )

    muse_noise_server.auto_reply_fn = _reply_4_options
    http = make_mock_account_http_client(valid_access_tokens={"acc_d1"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_d1",
            "refresh_token": "hatch_refresh:ref_d1",
            "node_id": "homelink-d1d1d1",
            "voice_replies_enabled": False,
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "opt_deny.json"),
        },
        http_client=http,
    )
    sink = AsyncQueueEventSink()
    try:
        await adapter.subscribe_events(sink)
        await adapter.dispatch_turn(
            TurnContext(
                turn_id="t-deny",
                node_id="esp-1",
                bot_id="muse-gadget",
                session_id="sess-deny",
                modality=TurnModality.TEXT,
                text="列出四个方案",
            )
        )
        approval_ev: OutboundEvent | None = None
        while True:
            ev = await asyncio.wait_for(sink.get(), timeout=4.0)
            if ev.event_type == EventType.APPROVAL_PROMPT:
                approval_ev = ev
            if ev.event_type == EventType.TASK_DONE:
                break
        assert approval_ev is not None
        ap_pl = approval_ev.to_abi_dict()["payload"]
        before_chat_count = len(muse_noise_server.received_chat_requests)

        ack = await adapter.submit_approval(
            ap_pl["approval_id"],
            ApprovalDecisionInput(
                approval_id=ap_pl["approval_id"],
                interaction_id=ap_pl["interaction_id"],
                decision=ApprovalDecisionValue.DENY,
                nonce_token="n" * 40,
                source=ApprovalSource.TOUCH_WIDGET,
                selected_option_index=2,
                selected_option_label="三",
            ),
        )
        assert ack.accepted is True
        await asyncio.sleep(0.1)
        assert len(muse_noise_server.received_chat_requests) == before_chat_count
    finally:
        await adapter.close()
        await http.aclose()
