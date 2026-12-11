"""Meta MUSE 二期全双工实时语音通话全链路离线单元测试。"""

from __future__ import annotations

import asyncio
import base64
import struct
import time
from pathlib import Path
from typing import Any

import pytest
from _muse_test_harness import LocalMuseNoiseServer, make_mock_account_http_client
from botbod_adapter_muse_gadget.adapter import MuseGadgetAdapter
from botbod_adapter_muse_gadget.voice_engine import (
    SILENCE_FRAME_24K,
    VOICE_FRAME_BYTES,
    VOICE_NATIVE_SAMPLE_RATE,
    MuseVoiceStreamHandle,
)
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AsyncQueueEventSink,
    EventType,
    VoiceCodec,
    VoiceSessionInput,
)


def _make_tone_pcm16le(num_samples: int, amplitude: int = 8000) -> bytes:
    """生成高能量单声道 16 位小端 PCM 波形（RMS 远高于 60 门限）。"""
    return struct.pack(
        f"<{num_samples}h",
        *[amplitude if (i % 2 == 0) else -amplitude for i in range(num_samples)],
    )


@pytest.mark.asyncio
async def test_realtime_voice_second_connection_framing_gate_barge_in_and_end_call(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """验证第二条 app_id=hatch-web 独立连接、首包顺序、直通/门控、三类下行与必发 end-call。"""
    http = make_mock_account_http_client(valid_access_tokens={"acc_v2"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_v2",
            "refresh_token": "hatch_refresh:ref_v2",
            "node_id": "homelink-242424",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "voice_p2.json"),
            "voice_half_duplex_gate": True,
        },
        http_client=http,
    )
    sink = AsyncQueueEventSink()
    try:
        # 1. 非 pcm16le 编码直接拒绝 INVALID_TURN_CONTEXT
        with pytest.raises(AdapterError) as exc_info:
            await adapter.open_voice_stream(
                VoiceSessionInput(
                    session_id="vs-opus",
                    node_id="esp32-v1",
                    sample_rate=24000,
                    channels=1,
                    codec=VoiceCodec.OPUS,
                )
            )
        assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

        # 先建立主对话连接，确保第二条实时语音连接物理隔离且零干扰主控制流
        await adapter.subscribe_events(sink)
        await asyncio.wait_for(muse_noise_server.register_received_event.wait(), timeout=3.0)
        assert len(muse_noise_server.received_register_msgs) == 1

        handle = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-main",
                node_id="esp32-v1",
                sample_rate=24000,
                channels=1,
                frame_samples=960,
                codec=VoiceCodec.PCM16LE,
            )
        )
        assert isinstance(handle, MuseVoiceStreamHandle)
        assert handle.active is True
        assert handle.sample_rate == VOICE_NATIVE_SAMPLE_RATE
        assert handle.codec == VoiceCodec.PCM16LE

        await asyncio.wait_for(muse_noise_server.voice_stream_opened_event.wait(), timeout=3.0)

        # 2. 校验第二条连接携带 app_id=hatch-web，且零调用 /api/gadget/control 或 link.register
        voice_conns = [
            c for c in muse_noise_server.received_connections if c["app_id"] == "hatch-web"
        ]
        assert len(voice_conns) == 1
        assert voice_conns[0]["control_methods"] == []
        opened_paths = voice_conns[0]["opened_paths"]
        assert not any(path == "/api/gadget/control" for _, _, path in opened_paths)
        assert len(muse_noise_server.received_register_msgs) == 1

        # 3. 严格校验首包控制行顺序：hatch.voice.call.start -> hatch.voice.capability.offer
        for _ in range(40):
            if len(muse_noise_server.received_voice_events) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(muse_noise_server.received_voice_events) >= 2
        ev0 = muse_noise_server.received_voice_events[0]
        ev1 = muse_noise_server.received_voice_events[1]
        assert ev0["type"] == "hatch.voice.call.start"
        assert ev0["device_id"] == "homelink-242424"
        assert ev0["call_media_type"] == "audio"
        assert ev0["proactive_greeting_enabled"] is False
        assert ev1 == {"type": "hatch.voice.capability.offer", "end_call_stop": 1}

        # 4. 24 kHz 1920B 零重采样直通上行
        tone_24k = _make_tone_pcm16le(960, amplitude=6000)
        assert len(tone_24k) == VOICE_FRAME_BYTES
        muse_noise_server.voice_audio_received_event.clear()
        await handle.send_audio(tone_24k)
        await asyncio.wait_for(muse_noise_server.voice_audio_received_event.wait(), timeout=2.0)
        up_append = [
            e
            for e in muse_noise_server.received_voice_events
            if e["type"] == "input_audio_buffer.append"
        ]
        assert len(up_append) == 1
        assert base64.b64decode(up_append[0]["audio"]) == tone_24k

        # 5. 下行三类音频事件解包 + 实时字幕 + 绝不重复发 tts_audio
        pcm_a = _make_tone_pcm16le(480, amplitude=4000)
        pcm_b = _make_tone_pcm16le(480, amplitude=5000)
        pcm_c = _make_tone_pcm16le(480, amplitude=4500)
        await muse_noise_server.push_voice_event(
            {
                "type": "continuous_audio_video.delta",
                "audio_delta": {"audio_frames": [base64.b64encode(pcm_a).decode("ascii")]},
            }
        )
        await muse_noise_server.push_voice_event(
            {
                "type": "response.output_audio.delta",
                "delta": base64.b64encode(pcm_b).decode("ascii"),
            }
        )
        await muse_noise_server.push_voice_event(
            {
                "type": "response.audio.delta",
                "delta": base64.b64encode(pcm_c).decode("ascii"),
            }
        )
        # 注入奇数长度非法音频块与超长 Base64 块，必须静默拦截不污染下行队列
        bad_odd_b64 = base64.b64encode(b"\x01\x02\x03").decode("ascii")
        await muse_noise_server.push_voice_event(
            {"type": "response.audio.delta", "delta": bad_odd_b64}
        )
        await muse_noise_server.push_voice_event(
            {"type": "response.output_audio_transcript.delta", "delta": "你好，我在听。"}
        )

        got_a = await asyncio.wait_for(handle.recv_audio(), timeout=2.0)
        got_b = await asyncio.wait_for(handle.recv_audio(), timeout=2.0)
        got_c = await asyncio.wait_for(handle.recv_audio(), timeout=2.0)
        assert got_a == pcm_a
        assert got_b == pcm_b
        assert got_c == pcm_c

        # 6. 半双工回声门控：刚播放完高能量下行音频处于 300ms 尾迹窗口 -> 上行自动替换 1920B 静音帧
        prev_len = len(muse_noise_server.received_voice_events)
        await handle.send_audio(tone_24k)
        for _ in range(30):
            if len(muse_noise_server.received_voice_events) > prev_len:
                break
            await asyncio.sleep(0.02)
        gated_ev = muse_noise_server.received_voice_events[-1]
        assert gated_ev["type"] == "input_audio_buffer.append"
        assert base64.b64decode(gated_ev["audio"]) == SILENCE_FRAME_24K

        # 7. switch_input_hold=True 门控 + 释放后恢复透传
        await muse_noise_server.push_voice_event(
            {"type": "hatch.voice.switch_input_hold", "held": True}
        )
        await asyncio.sleep(0.05)
        assert handle.voice_session is not None
        assert handle.voice_session.held is True

        # 8. 云端 VAD speech_started -> 清队列、递增代际、触发 iter_events 与打断回调
        barge_callbacks: list[tuple[str, int]] = []
        handle.set_on_upstream_barge_in(lambda reason, gen: barge_callbacks.append((reason, gen)))
        # 先塞一帧旧音频验证会被清空
        await muse_noise_server.push_voice_event(
            {"type": "response.audio.delta", "delta": base64.b64encode(pcm_a).decode("ascii")}
        )
        await asyncio.sleep(0.05)
        gen_before = handle.generation_id
        await muse_noise_server.push_voice_event({"type": "input_audio_buffer.speech_started"})

        ev_iter = handle.iter_events()
        barge_ev = await asyncio.wait_for(ev_iter.__anext__(), timeout=2.0)
        assert barge_ev["type"] == "barge_in"
        assert barge_ev["source"] == "upstream_vad"
        assert barge_ev["generation_id"] == gen_before + 1
        assert handle.generation_id == gen_before + 1
        assert barge_callbacks == [("upstream_vad_interrupt", gen_before + 1)]

        # speech_started 归零了 audible_until_ms，再解除 held 后发真麦音应透传非零帧
        await muse_noise_server.push_voice_event(
            {"type": "hatch.voice.switch_input_hold", "held": False}
        )
        await asyncio.sleep(0.05)
        prev_len = len(muse_noise_server.received_voice_events)
        await handle.send_audio(tone_24k)
        for _ in range(30):
            if len(muse_noise_server.received_voice_events) > prev_len:
                break
            await asyncio.sleep(0.02)
        unmuted_ev = muse_noise_server.received_voice_events[-1]
        assert base64.b64decode(unmuted_ev["audio"]) == tone_24k

        # 9. 本地 interrupt() 递增代际、清空积压并维持连接存活
        gen_mid = handle.generation_id
        await handle.interrupt("user_interrupt")
        assert handle.generation_id == gen_mid + 1
        assert handle.is_connected is True

        # 验证实时字幕发射了 text_delta(suppress_auto_tts=True)，且全程零发射 tts_audio
        await asyncio.sleep(0.05)
        emitted = sink.drain()
        assert any(
            e.event_type == EventType.TEXT_DELTA
            and e.to_abi_dict()["payload"].get("text") == "你好，我在听。"
            and e.to_abi_dict()["payload"].get("suppress_auto_tts") is True
            for e in emitted
        )
        assert not any(e.event_type == EventType.TTS_AUDIO for e in emitted)

        # 10. 主动挂断必发 POST /voice/end-call
        await handle.close()
        await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=2.0)
        assert len(muse_noise_server.received_end_calls) == 1
        end_body = muse_noise_server.received_end_calls[0]
        assert end_body["call_id"] == ev0["call_id"]
        assert "call_started_at" in end_body and "call_ended_at" in end_body
        assert handle.active is False
    finally:
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_realtime_voice_fallback_resample_abnormal_drop_and_watchdog_end_call(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """验证绕过网关 16 kHz 兜底重采样、异常断链补发 /voice/end-call、以及看门狗自动挂断。"""
    http = make_mock_account_http_client(valid_access_tokens={"acc_v3"}, valid_refresh_tokens={})
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_v3",
            "refresh_token": "hatch_refresh:ref_v3",
            "node_id": "homelink-353535",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "voice_drop.json"),
            "voice_half_duplex_gate": False,
        },
        http_client=http,
        voice_idle_timeout_s=0.25,
        voice_max_duration_s=5.0,
    )
    try:
        # 1. 绕过网关直接传入 16 kHz PCM16LE -> 插件兜底重采样到 24 kHz 1920B 帧
        handle1 = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-16k",
                node_id="esp32-v2",
                sample_rate=16000,
                channels=1,
                frame_samples=640,
                codec=VoiceCodec.PCM16LE,
            )
        )
        tone_16k = _make_tone_pcm16le(640, amplitude=7000)  # 40ms @ 16kHz -> 40ms @ 24kHz = 1920B
        muse_noise_server.voice_audio_received_event.clear()
        await handle1.send_audio(tone_16k)
        await asyncio.wait_for(muse_noise_server.voice_audio_received_event.wait(), timeout=2.0)
        appends = [
            e
            for e in muse_noise_server.received_voice_events
            if e["type"] == "input_audio_buffer.append"
        ]
        assert len(appends) >= 1
        assert len(base64.b64decode(appends[-1]["audio"])) == VOICE_FRAME_BYTES

        # 2. 服务端异常强断第二条连接 -> 客户端自动重拨补发 /voice/end-call 释放云端槽位
        muse_noise_server.end_call_received_event.clear()
        await muse_noise_server.force_drop_voice_connection()
        await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=4.0)
        assert len(muse_noise_server.received_end_calls) >= 1
        assert handle1.voice_session is not None
        assert handle1.voice_session.end_call_sent is True

        # 3. 静默看门狗触发自动优雅挂断并必发 /voice/end-call
        muse_noise_server.end_call_received_event.clear()
        prev_end_calls = len(muse_noise_server.received_end_calls)
        handle2 = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-watchdog",
                node_id="esp32-v2",
                sample_rate=24000,
                channels=1,
                codec=VoiceCodec.PCM16LE,
            )
        )
        await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=3.0)
        assert len(muse_noise_server.received_end_calls) == prev_end_calls + 1
        assert handle2.voice_session is not None
        assert handle2.voice_session.closed is True

        # 4. 云端 session_control/stop 触发优雅挂断并发 /voice/end-call
        muse_noise_server.end_call_received_event.clear()
        prev_end_calls = len(muse_noise_server.received_end_calls)
        handle3 = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-stop",
                node_id="esp32-v2",
                sample_rate=24000,
                channels=1,
                codec=VoiceCodec.PCM16LE,
            )
        )
        await muse_noise_server.push_voice_event(
            {
                "type": "conversation.item.added",
                "item": {"type": "session_control", "name": "stop"},
            }
        )
        await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=3.0)
        assert len(muse_noise_server.received_end_calls) == prev_end_calls + 1
        assert handle3.voice_session is not None
        assert handle3.voice_session.closed is True
    finally:
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_end_to_end_p2_full_duplex_voice_gateway_hub_muse_bridge(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """纵贯 P2 实时语音全链路：16k 设备 <-> 网关单点重采样 <-> MuseGadgetAdapter <-> 云端。"""
    try:
        from botbod_hub.config import load_config
        from botbod_hub.core import HubCore
        from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
        from botbod_hub.media.bbp_audio import encode_bbp_audio_frame, parse_bbp_audio_frame
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"当前环境未安装 botbod_hub 依赖: {exc}")

    empty_plugins = tmp_path / "empty_plugins"
    empty_plugins.mkdir(parents=True, exist_ok=True)
    hub_cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub_p2.sqlite3",
            "audit_ledger_path": tmp_path / "audit_p2.jsonl",
            "plugins_dir": empty_plugins,
            "media_stub_mode": "deterministic",
            "provisioning_hmac_secret": "test-p2-duplex-secret",
        },
    )
    core = HubCore(hub_cfg)
    http = make_mock_account_http_client(
        valid_access_tokens={"acc_p2_e2e"}, valid_refresh_tokens={}
    )
    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_p2_e2e",
            "refresh_token": "hatch_refresh:ref_p2_e2e",
            "node_id": "homelink-p20001",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "p2_e2e.json"),
            "voice_half_duplex_gate": False,
        },
        http_client=http,
    )

    # 通过标准 manifest 能力标记注册至核心路由器（与 PluginLoader 加载一致，零厂商特判）
    from botbod_hub.core.plugin_loader import AdapterCapabilities, AdapterManifest

    manifest_data = {
        "schema_version": "1.0",
        "id": "muse-gadget",
        "display_name": "Meta MUSE",
        "version": "0.1.0",
        "maturity": "companion-sdk",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "description": "P2 E2E test",
        "entrypoint": "botbod_adapter_muse_gadget:MuseGadgetAdapter",
        "capabilities": AdapterCapabilities(
            async_task=True,
            realtime_voice=True,
            outbound_mcp=True,
            approval_native=True,
        ).model_dump(),
        "config_schema": {"type": "object", "properties": {}},
        "author": "Test",
        "license": "Apache-2.0",
    }
    manifest = AdapterManifest.model_validate(manifest_data)
    core.router.register_adapter("muse-gadget", adapter, manifest=manifest, make_default=True)

    sent_json: list[dict[str, Any]] = []
    sent_audio: list[bytes] = []
    seq_counter = 0

    def _next_seq() -> int:
        nonlocal seq_counter
        seq_counter += 1
        return seq_counter

    async def _send_json(frame: dict[str, Any]) -> None:
        sent_json.append(frame)

    async def _send_bytes(raw: bytes) -> None:
        sent_audio.append(raw)

    async def _on_reg(_node_id: str) -> None:
        return None

    await core.startup()
    try:
        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="esp32-p2-01",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "device.manifest",
                "id": "m-p2-1",
                "ts": int(time.time() * 1000),
                "seq": 1,
                "payload": {
                    "node_id": "esp32-p2-01",
                    "model_id": "waveshare-s3-175c",
                    "display_name": "微雪 1.75C",
                    "firmware_version": "0.2.0",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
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

        # 1. 16 kHz 设备打开 voice.session -> 网关协商 24 kHz 上游，单点重采样
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-open-1",
                "ts": int(time.time() * 1000),
                "seq": 2,
                "payload": {
                    "session_id": "sess-duplex-1",
                    "action": "open",
                    "bot_id": "muse-gadget",
                    "codec": "pcm16le",
                    "sample_rate": 16000,
                    "frame_ms": 40,
                },
            }
        )
        assert any(
            f.get("type") == "voice.session" and f.get("payload", {}).get("action") == "opened"
            for f in sent_json
        )
        bridge = translator._active_voice_sessions["sess-duplex-1"]
        assert bridge.sample_rate == 16000
        assert bridge.upstream_sample_rate == 24000
        assert bridge.using_fallback is False

        # 2. 端侧上行 40ms @ 16 kHz (1280B) -> 网关重采样 24 kHz (1920B) -> MUSE 直通收到 1920B
        device_pcm_16k = _make_tone_pcm16le(640, amplitude=5000)
        in_frame = encode_bbp_audio_frame(
            device_pcm_16k,
            codec="pcm16le",
            sample_rate_hz=16000,
            channels=1,
            frame_ms=40,
            seq=1,
            timestamp_ms=40,
        )
        muse_noise_server.voice_audio_received_event.clear()
        await translator.handle_inbound_binary(in_frame)
        await asyncio.wait_for(muse_noise_server.voice_audio_received_event.wait(), timeout=2.0)
        up_ev = [
            e
            for e in muse_noise_server.received_voice_events
            if e["type"] == "input_audio_buffer.append"
        ][-1]
        assert len(base64.b64decode(up_ev["audio"])) == VOICE_FRAME_BYTES

        # 3. 云端推送 24 kHz (1920B) -> 网关抗混叠降采样 16 kHz (1280B) 下发设备二进制帧
        cloud_pcm_24k = _make_tone_pcm16le(960, amplitude=4000)
        cloud_b64 = base64.b64encode(cloud_pcm_24k).decode("ascii")
        await muse_noise_server.push_voice_event(
            {"type": "response.output_audio.delta", "delta": cloud_b64}
        )
        for _ in range(50):
            if sent_audio:
                break
            await asyncio.sleep(0.02)
        assert len(sent_audio) >= 1
        parsed_down = parse_bbp_audio_frame(sent_audio[0])
        assert parsed_down.header.sample_rate_hz == 16000
        assert parsed_down.header.codec == "pcm16le"
        assert len(parsed_down.payload) == 1280

        # 4. 云端 VAD speech_started -> 经网关双通道去重下发且仅下发 1 条 voice.session(barge_in)
        await muse_noise_server.push_voice_event({"type": "input_audio_buffer.speech_started"})
        for _ in range(50):
            if any(
                f.get("type") == "voice.session"
                and f.get("payload", {}).get("action") == "barge_in"
                for f in sent_json
            ):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.08)
        barge_frames = [
            f
            for f in sent_json
            if f.get("type") == "voice.session" and f.get("payload", {}).get("action") == "barge_in"
        ]
        assert len(barge_frames) == 1
        assert barge_frames[0]["payload"]["session_id"] == "sess-duplex-1"

        # 5. 端侧关闭 voice.session -> 触发 /voice/end-call
        muse_noise_server.end_call_received_event.clear()
        await translator.handle_inbound_envelope(
            {
                "version": "1.0",
                "type": "voice.session",
                "id": "vs-close-1",
                "ts": int(time.time() * 1000),
                "seq": 3,
                "payload": {
                    "session_id": "sess-duplex-1",
                    "action": "close",
                },
            }
        )
        await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=2.0)
        assert len(muse_noise_server.received_end_calls) >= 1
    finally:
        await core.shutdown()
        await adapter.close()
        await http.aclose()


@pytest.mark.asyncio
async def test_realtime_voice_resilience_cancel_redial_token_refresh_and_antialias_resample(
    tmp_path: Path,
    muse_noise_server: LocalMuseNoiseServer,
) -> None:
    """回归验证：end-call 假成功+401刷新重拨、close取消释放哨兵、并发防泄漏与48k->24k抗混叠。"""
    import math

    from botbod_adapter_muse_gadget.account_client import VmDescriptor
    from botbod_adapter_muse_gadget.config import MuseGadgetConfig
    from botbod_adapter_muse_gadget.voice_engine import (
        MuseRealtimeVoiceSession,
        _pcm16le_rms,
        resample_pcm16le_mono,
    )

    # 1. 验证 48 kHz -> 24 kHz 降采样抗混叠低通滤波：18 kHz 高频被显著衰减，1 kHz 低频完整保留
    n_48k = 960
    high_48k = struct.pack(
        f"<{n_48k}h",
        *[int(12000 * math.sin(2.0 * math.pi * 18000.0 * i / 48000.0)) for i in range(n_48k)],
    )
    low_48k = struct.pack(
        f"<{n_48k}h",
        *[int(12000 * math.sin(2.0 * math.pi * 1000.0 * i / 48000.0)) for i in range(n_48k)],
    )
    high_24k = resample_pcm16le_mono(high_48k, 48000, 24000)
    low_24k = resample_pcm16le_mono(low_48k, 48000, 24000)
    assert len(high_24k) == 960  # 480 samples * 2B
    assert _pcm16le_rms(high_24k) < _pcm16le_rms(high_48k) * 0.25
    assert _pcm16le_rms(low_24k) > _pcm16le_rms(low_48k) * 0.85

    # 2. 验证 _send_end_call_on_active_conn 遇断连 fut=0 时返回 False 并触发 redial + 401 刷新
    redial_tokens_seen: list[str] = []
    refresh_calls = 0

    async def _refresh_vm() -> tuple[str, str]:
        nonlocal refresh_calls
        refresh_calls += 1
        return "vm-refreshed", "fresh-vm-tok"

    cfg = MuseGadgetConfig.from_mapping(
        {
            "node_id": "homelink-898989",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "redial_ref.json"),
        }
    )
    sess = MuseRealtimeVoiceSession(
        config=cfg,
        node_id="homelink-898989",
        vm_id="vm-old",
        vm_auth_token="expired-vm-tok",
        session_id="vs-redial-401",
        refresh_vm_token=_refresh_vm,
    )
    sess.admitted = True
    sess._ws = object()
    sess._cipher = object()
    sess._recv_task = asyncio.create_task(asyncio.sleep(10.0))

    async def _fail_live_send(_frame: Any) -> None:
        # 模拟写入内核后对端立即断连导致 fut 被置 0
        if sess._end_call_fut is not None and not sess._end_call_fut.done():
            sess._end_call_fut.set_result(0)

    sess._send_envelope = _fail_live_send  # type: ignore[method-assign]
    assert await sess._send_end_call_on_active_conn(b"{}") is False
    assert sess.end_call_sent is False
    sess._recv_task.cancel()
    await asyncio.gather(sess._recv_task, return_exceptions=True)

    # 模拟 redial 首次用旧 token 遇 401，自动调用 _refresh_vm 刷新后重拨补发 /voice/end-call
    orig_dial = sess._dial_noise_connection

    async def _dial_once_401(*, timeout_s: float) -> Any:
        redial_tokens_seen.append(sess._vm_auth_token)
        if sess._vm_auth_token == "expired-vm-tok":
            raise AdapterError(
                AdapterErrorCode.AUTH_EXPIRED,
                "vm token expired",
                retryable=True,
                upstream_status=401,
            )
        return await orig_dial(timeout_s=timeout_s)

    sess._dial_noise_connection = _dial_once_401  # type: ignore[method-assign]
    muse_noise_server.end_call_received_event.clear()
    ok_redial = await sess._send_end_call_via_redial(
        b'{"call_id":"c-redial","call_started_at":"t0","call_ended_at":"t1"}'
    )
    assert ok_redial is True
    assert refresh_calls == 1
    assert redial_tokens_seen == ["expired-vm-tok", "fresh-vm-tok"]
    await asyncio.wait_for(muse_noise_server.end_call_received_event.wait(), timeout=2.0)

    # 3. 验证 close() 在 end-call 期被 cancel() 时依然推哨兵、毁密钥且不挂死 iter_audio
    sess_cancel = MuseRealtimeVoiceSession(
        config=cfg,
        node_id="homelink-898989",
        vm_id="vm-c",
        vm_auth_token="tok-c",
        session_id="vs-cancel",
    )
    await sess_cancel.connect()
    block_redial = asyncio.Event()

    async def _hang_active(_b: bytes) -> bool:
        return False

    async def _hang_redial(_b: bytes) -> bool:
        block_redial.set()
        await asyncio.sleep(10.0)
        return False

    sess_cancel._send_end_call_on_active_conn = _hang_active  # type: ignore[method-assign]
    sess_cancel._send_end_call_via_redial = _hang_redial  # type: ignore[method-assign]

    async def _consume_audio() -> list[bytes]:
        return [c async for c in sess_cancel.iter_audio()]

    consumer = asyncio.create_task(_consume_audio())
    close_task = asyncio.create_task(sess_cancel.close(reason="cancel_test"))
    await asyncio.wait_for(block_redial.wait(), timeout=2.0)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    # 即使 close 被取消，iter_audio 必须立刻干净退出且底层资源已清空
    chunks = await asyncio.wait_for(consumer, timeout=1.5)
    assert chunks == []
    assert sess_cancel._ws is None
    assert sess_cancel._cipher is None

    # 4. 验证 open_voice_stream 缓存陈旧 vm_auth_token 遇 401 时自动刷新 discover_vm 并重连成功
    http = make_mock_account_http_client(
        valid_access_tokens={"acc_voice_ref"},
        valid_refresh_tokens={},
    )
    seen_ws_auth: list[str] = []

    async def _auth_checking_ws(url: str, **kwargs: Any) -> Any:
        import websockets

        hdrs = kwargs.get("additional_headers") or {}
        auth_val = str(hdrs.get("Authorization") or "")
        seen_ws_auth.append(auth_val)
        if "stale-cached-token" in auth_val:
            raise AdapterError(
                AdapterErrorCode.AUTH_EXPIRED,
                "stale vm token",
                retryable=True,
                upstream_status=401,
            )
        return await websockets.connect(url, **kwargs)

    adapter = MuseGadgetAdapter(
        {
            "access_token": "acc_voice_ref",
            "refresh_token": "hatch_refresh:ref_voice_ref",
            "node_id": "homelink-414141",
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_ws_url_override": muse_noise_server.ws_url,
            "credentials_state_path": str(tmp_path / "stale_vm_voice.json"),
        },
        http_client=http,
        ws_connector=_auth_checking_ws,
    )
    try:
        # 注入一个陈旧缓存的 _last_vm
        adapter._last_vm = VmDescriptor(
            vm_id="vm-old",
            vm_auth_token="stale-cached-token",
            vm_ws_url=muse_noise_server.ws_url,
            vm_state="RUNNING",
            is_default=True,
        )
        handle = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-stale-retry",
                node_id="esp32-v1",
                sample_rate=24000,
                channels=1,
                codec=VoiceCodec.PCM16LE,
            )
        )
        assert handle.active is True
        assert len(seen_ws_auth) == 2
        assert "stale-cached-token" in seen_ws_auth[0]
        assert "stale-cached-token" not in seen_ws_auth[1]
        await handle.close()
    finally:
        await adapter.close()
        await http.aclose()
