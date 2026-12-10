"""校验 Coze Realtime WebSocket 全双工语音流、百毫秒打断、连续轮次与非法采样率拒绝。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import websockets
from botbod_adapter_coze import CozeAdapter, CozeVoiceStreamHandle
from botbod_adapter_sdk import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    AsyncQueueEventSink,
    EventType,
    VoiceCodec,
    VoiceSessionInput,
)

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from _coze_test_harness import (  # noqa: E402
    LocalCozeHttpServer,
    LocalCozeWsServer,
    assert_valid_error_envelope,
    assert_valid_outbound_event,
    assert_valid_voice_handle,
)


@pytest.mark.parametrize("sample_rate", [16000, 24000, 48000])
async def test_realtime_voice_full_duplex_supported_sample_rates(
    sample_rate: int,
    coze_http_server: LocalCozeHttpServer,
    coze_ws_server: LocalCozeWsServer,
) -> None:
    """校验 16000/24000/48000 Hz 合法采样率建连、二进制上行、音频与字幕下行及优雅释放。"""
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": coze_ws_server.ws_base_url,
            "access_token": coze_ws_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id=f"vs-{sample_rate}",
                node_id="esp32-voice-01",
                sample_rate=sample_rate,
                channels=1,
                frame_samples=960,
                codec=VoiceCodec.OPUS if sample_rate == 16000 else VoiceCodec.PCM16LE,
            )
        )
        assert isinstance(handle, CozeVoiceStreamHandle)
        assert_valid_voice_handle(handle)
        assert handle.is_connected is True

        pcm_frame = b"\x01\x02" * 480
        await handle.send_audio(pcm_frame)

        received_audio = []
        received_text = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (len(received_audio) < 4 or not received_text):
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TTS_AUDIO:
                    received_audio.append(ev)
                elif ev.event_type == EventType.TEXT_DELTA:
                    received_text.append(ev)
            except TimeoutError:
                continue

        assert len(coze_ws_server.voice_frames_received) >= 1
        assert coze_ws_server.voice_frames_received[0] == pcm_frame
        assert len(received_audio) >= 4
        assert len(received_text) >= 1

        await handle.close()
        assert handle.active is False
        assert adapter.active_voice_stream_count == 0
    finally:
        await adapter.close()


async def test_realtime_voice_rejects_8000hz_sample_rate(
    coze_http_server: LocalCozeHttpServer,
    coze_ws_server: LocalCozeWsServer,
) -> None:
    """校验传入 8000 Hz 非法采样率时直接拒绝并抛出 INVALID_TURN_CONTEXT。"""
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": coze_ws_server.ws_base_url,
            "access_token": coze_ws_server.access_token,
        }
    )
    try:
        with pytest.raises(AdapterError) as exc_info:
            await adapter.open_voice_stream(
                {
                    "session_id": "vs-8k-bad",
                    "node_id": "esp32-voice-02",
                    "sample_rate": 8000,
                    "channels": 1,
                    "frame_samples": 320,
                    "codec": "pcm16le",
                }
            )
        err_dict = assert_valid_error_envelope(exc_info.value)
        assert err_dict["code"] == AdapterErrorCode.INVALID_TURN_CONTEXT
        assert err_dict["retryable"] is False
        assert adapter.active_voice_stream_count == 0
    finally:
        await adapter.close()


async def test_realtime_voice_sub100ms_interrupt_and_immediate_next_turn(
    coze_http_server: LocalCozeHttpServer,
    coze_ws_server: LocalCozeWsServer,
) -> None:
    """校验播报期百毫秒级打断（清缓冲、直发 response.cancel、隔离旧片）且连接存活立即续聊。"""
    coze_ws_server.burst_chunks_per_frame = 8
    coze_ws_server.chunk_interval_s = 0.03

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": coze_ws_server.ws_base_url,
            "access_token": coze_ws_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-interrupt",
                "node_id": "esp32-voice-03",
                "sample_rate": 24000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )

        # 第 1 轮讲话：触发服务端连续下发 8 个音频分片
        await handle.send_audio(b"\xaa\xbb" * 240)
        got_first_audio = False
        for _ in range(30):
            ev = await asyncio.wait_for(sink.get(), timeout=1.0)
            assert_valid_outbound_event(ev)
            if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final:
                got_first_audio = True
                break
        assert got_first_audio

        # 触发百毫秒级打断
        t0 = time.perf_counter()
        await handle.interrupt(reason="wake_word_detected")
        ack_ok = await handle.wait_interrupted_ack(timeout_s=0.5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert ack_ok is True
        assert elapsed_ms < 100.0, f"打断及服务端回执耗时过长: {elapsed_ms:.2f} ms"
        assert handle.generation_id == 1
        assert coze_ws_server.interrupted_count >= 1
        assert handle.is_connected is True

        # 等待一小段时间确认旧轮次迟到分片绝不会继续向 sink 投递
        await asyncio.sleep(0.08)
        after_interrupt_events = sink.drain()
        for ev in after_interrupt_events:
            assert_valid_outbound_event(ev)
        interrupted_finals = [
            ev
            for ev in after_interrupt_events
            if ev.event_type == EventType.TTS_AUDIO and ev.payload.final
        ]
        assert len(interrupted_finals) == 1
        # 打断标记后绝不应再收到非 final 的旧轮次音频块
        stale_chunks = [
            ev
            for ev in after_interrupt_events
            if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final
        ]
        assert stale_chunks == []

        # 紧接着复用同一连接立即开启第 2 轮语音对话
        await adapter.send_voice_audio("vs-interrupt", b"\xcc\xdd" * 240)
        round2_audio = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(round2_audio) < 2:
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final:
                    round2_audio.append(ev)
            except TimeoutError:
                continue
        assert len(round2_audio) >= 2
        assert len(coze_ws_server.voice_frames_received) == 2
    finally:
        await adapter.close()


async def test_realtime_voice_invalid_token_4401_redacted(
    coze_http_server: LocalCozeHttpServer,
    coze_ws_server: LocalCozeWsServer,
) -> None:
    """校验 Realtime WebSocket 错误令牌关闭码 4401 映射 AUTH_INVALID 且零泄露密钥。"""
    bad_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTYifQ.secretSignatureXYZ"
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": coze_ws_server.ws_base_url,
            "access_token": bad_jwt,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-4401",
                "node_id": "esp32-voice-04",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        err_event = None
        for _ in range(30):
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TASK_ERROR:
                    err_event = ev
                    break
            except TimeoutError:
                continue

        assert err_event is not None
        err_dict = assert_valid_error_envelope(err_event.payload)
        assert err_dict["code"] == AdapterErrorCode.AUTH_INVALID
        assert bad_jwt not in err_dict["message"]
        assert handle.active is False
    finally:
        await adapter.close()


async def test_cancel_task_interrupts_active_voice_stream(
    coze_http_server: LocalCozeHttpServer,
    coze_ws_server: LocalCozeWsServer,
) -> None:
    """校验 cancel_task 在同会话有活跃语音流时同步触发百毫秒级打断。"""
    coze_http_server.delta_chunks = ["片1", "片2"]
    coze_http_server.delta_interval_s = 0.2

    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": coze_ws_server.ws_base_url,
            "access_token": coze_ws_server.access_token,
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "sess-joint-cancel",
                "node_id": "esp32-joint",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "opus",
            }
        )
        await handle.send_audio(b"\x01\x02" * 240)
        ack = await adapter.dispatch_turn(
            {
                "turn_id": "turn-joint",
                "node_id": "esp32-joint",
                "bot_id": "coze",
                "session_id": "sess-joint-cancel",
                "modality": "text",
                "text": "同步取消",
            }
        )
        await asyncio.sleep(0.05)
        cancel_ack = await adapter.cancel_task(ack.task_id)
        assert cancel_ack.cancelled is True
        ack_ok = await handle.wait_interrupted_ack(timeout_s=0.5)
        assert ack_ok is True
        assert coze_ws_server.interrupted_count >= 1
    finally:
        await adapter.close()


async def test_realtime_voice_malformed_non_dict_data_does_not_crash_downlink(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验下行畸形非字典 data 字段不会触发 AttributeError 崩溃且后续合法帧正常接收。"""
    async def _handler(ws: Any) -> None:
        await ws.send(json.dumps({"event_type": "response.audio.delta", "data": "not_a_dict"}))
        await ws.send(
            json.dumps({"event_type": "response.audio_transcript.delta", "data": ["not", "dict"]})
        )
        await ws.send(
            json.dumps(
                {
                    "event_type": "response.audio_transcript.delta",
                    "delta": "畸形帧后依然存活",
                },
                ensure_ascii=False,
            )
        )
        await asyncio.sleep(0.15)

    srv = await websockets.serve(_handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": "pat_malformed_test_token",
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-malformed",
                "node_id": "esp32-malformed",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        received_texts = []
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not received_texts:
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TEXT_DELTA:
                    received_texts.append(ev.payload.text)
            except TimeoutError:
                continue

        assert received_texts == ["畸形帧后依然存活"]
        assert handle.active is True
        assert handle.is_connected is True
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()


async def test_realtime_voice_downlink_unexpected_exception_cleans_handle_and_emits_error(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 _downlink_loop 遇到未预期异常时立即置 active=False 并发射脱敏 PROTOCOL_ERROR。"""
    secret_tok = "raw_downlink_secret_99887766"

    async def _handler(ws: Any) -> None:
        await ws.send(
            json.dumps(
                {
                    "event_type": "response.audio_transcript.delta",
                    "delta": "trigger_boom",
                }
            )
        )
        await asyncio.sleep(0.2)

    srv = await websockets.serve(_handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": secret_tok,
        }
    )
    captured: list[Any] = []

    class _BoomOnTextSink:
        async def emit(self, event: Any) -> None:
            if event.event_type == EventType.TEXT_DELTA:
                raise RuntimeError(f"boom with {secret_tok}")
            captured.append(event)

    await adapter.subscribe_events(_BoomOnTextSink())
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-downlink-boom",
                "node_id": "esp32-boom",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        for _ in range(30):
            if any(ev.event_type == EventType.TASK_ERROR for ev in captured):
                break
            await asyncio.sleep(0.02)

        assert handle.active is False
        assert handle.is_connected is False
        assert adapter.active_voice_stream_count == 0
        err_ev = next(ev for ev in captured if ev.event_type == EventType.TASK_ERROR)
        err_dict = assert_valid_error_envelope(err_ev.payload)
        assert err_dict["code"] == AdapterErrorCode.PROTOCOL_ERROR
        assert secret_tok not in err_dict["message"]
        assert any(
            ev.event_type == EventType.AGENT_STATUS
            and ev.payload.state == AgentLifecycleState.ERROR
            for ev in captured
        )
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()


@pytest.mark.parametrize("close_code", [4401, 1011])
async def test_realtime_voice_4401_and_1011_cleanup_uplink_task_zero_leak(
    close_code: int,
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验服务端 4401 鉴权拒绝或 1011 中途断链后立即彻底清理 _uplink_task，无孤儿协程泄漏。"""
    async def _handler(ws: Any) -> None:
        await asyncio.sleep(0.02)
        await ws.close(code=close_code, reason="server_drop")

    srv = await websockets.serve(_handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": "pat_drop_test_token",
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": f"vs-drop-{close_code}",
                "node_id": "esp32-drop",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        session_obj = handle._session
        assert session_obj is not None
        assert session_obj._uplink_task is not None

        err_ev = None
        for _ in range(30):
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TASK_ERROR:
                    err_ev = ev
                    break
            except TimeoutError:
                continue

        assert err_ev is not None
        expected_code = (
            AdapterErrorCode.AUTH_INVALID
            if close_code == 4401
            else AdapterErrorCode.BRIDGE_DISCONNECTED
        )
        assert err_ev.payload.code == expected_code
        assert handle.active is False
        assert handle.is_connected is False
        assert adapter.active_voice_stream_count == 0
        # 在调用 adapter.close() 之前，上行协程也必须已被彻底回收结束
        assert session_obj._uplink_task.done() is True
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()


async def test_realtime_voice_send_control_disconnected_raises_bridge_disconnected(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验 send_control 在底层连接发送失败时封装抛出 BRIDGE_DISCONNECTED 异常。"""
    srv = await websockets.serve(lambda ws: asyncio.sleep(0.5), "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": "pat_ctrl_disconnect_token",
        }
    )
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-ctrl-drop",
                "node_id": "esp32-ctrl",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        assert handle._session is not None
        # 强制关闭底层传输但刻意保留标志一瞬，测试 send_control 内部捕获 ConnectionClosed/OSError
        await handle._session._ws.close()
        with pytest.raises(AdapterError) as exc_info:
            await handle.send_control({"type": "session.update", "data": {"x": 1}})
        err_dict = assert_valid_error_envelope(exc_info.value)
        assert err_dict["code"] == AdapterErrorCode.BRIDGE_DISCONNECTED
        assert handle.active is False
        assert handle.is_connected is False
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()


async def test_realtime_voice_interrupt_immediate_resume_blocks_stale_untagged_audio(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验打断后未等回执即续聊时，迟到无代际残片被阻断且第 2 轮正常收音。"""
    stale_b64 = base64.b64encode(b"STALE_TURN1_LEAK").decode("ascii")
    turn2_b64 = base64.b64encode(b"FRESH_TURN2_AUDIO").decode("ascii")
    server_saw_cancel = asyncio.Event()

    async def _handler(ws: Any) -> None:
        turn_idx = 0
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            async for msg in ws:
                if isinstance(msg, bytes):
                    turn_idx += 1
                    if turn_idx == 1:
                        await ws.send(
                            json.dumps(
                                {
                                    "event_type": "response.audio.delta",
                                    "chunk_b64": base64.b64encode(b"TURN1_FIRST").decode("ascii"),
                                }
                            )
                        )
                    else:
                        # 模拟网络在途：收到第 2 轮后先延时发回无代际旧残片，再发确认与新音频
                        await asyncio.sleep(0.02)
                        await ws.send(
                            json.dumps(
                                {
                                    "event_type": "response.audio.delta",
                                    "chunk_b64": stale_b64,
                                }
                            )
                        )
                        await ws.send(json.dumps({"event_type": "response.interrupted"}))
                        await ws.send(
                            json.dumps(
                                {
                                    "event_type": "response.audio.delta",
                                    "chunk_b64": turn2_b64,
                                }
                            )
                        )
                elif isinstance(msg, str):
                    ctrl = json.loads(msg)
                    if ctrl.get("type") == "response.cancel":
                        server_saw_cancel.set()

    srv = await websockets.serve(_handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": "pat_stale_leak_test",
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-stale-gate",
                "node_id": "esp32-stale",
                "sample_rate": 24000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        await handle.send_audio(b"\x01\x02" * 240)
        got_turn1 = False
        for _ in range(30):
            ev = await asyncio.wait_for(sink.get(), timeout=1.0)
            if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final:
                got_turn1 = True
                break
        assert got_turn1

        # 打断后不等待 response.interrupted，1ms 内极速续聊第 2 轮
        await handle.interrupt(reason="rapid_barge_in")
        await asyncio.sleep(0.001)
        await handle.send_audio(b"\x03\x04" * 240)

        await asyncio.wait_for(server_saw_cancel.wait(), timeout=1.0)
        received_chunks: list[str] = []
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and turn2_b64 not in received_chunks:
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                assert_valid_outbound_event(ev)
                if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final:
                    received_chunks.append(ev.payload.chunk_b64)
            except TimeoutError:
                continue

        assert stale_b64 not in received_chunks
        assert turn2_b64 in received_chunks
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()


async def test_realtime_voice_interrupt_without_server_ack_recovers_after_fallback_window(
    coze_http_server: LocalCozeHttpServer,
) -> None:
    """校验对端永不回传打断确认时，超过安全回退窗后第 2 轮音频仍可正常恢复。"""
    turn2_b64 = base64.b64encode(b"FALLBACK_TURN2_AUDIO").decode("ascii")
    server_saw_turn1 = asyncio.Event()

    async def _handler(ws: Any) -> None:
        turn_idx = 0
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            async for msg in ws:
                if isinstance(msg, bytes):
                    turn_idx += 1
                    if turn_idx == 1:
                        server_saw_turn1.set()
                    elif turn_idx == 2:
                        # 刻意等待略超安全回退窗再发送第 2 轮音频（且不发 response.interrupted）
                        await asyncio.sleep(0.4)
                        await ws.send(
                            json.dumps(
                                {
                                    "event_type": "response.audio.delta",
                                    "chunk_b64": turn2_b64,
                                }
                            )
                        )

    srv = await websockets.serve(_handler, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    adapter = CozeAdapter(
        {
            "api_base": coze_http_server.base_url,
            "ws_base": f"ws://127.0.0.1:{port}",
            "access_token": "pat_fallback_test",
        }
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    try:
        handle = await adapter.open_voice_stream(
            {
                "session_id": "vs-no-ack-fallback",
                "node_id": "esp32-fallback",
                "sample_rate": 16000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            }
        )
        await handle.send_audio(b"\x11\x22" * 160)
        await asyncio.wait_for(server_saw_turn1.wait(), timeout=1.0)
        await handle.interrupt(reason="no_ack_server")
        await handle.send_audio(b"\x33\x44" * 160)

        received_chunks: list[str] = []
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and turn2_b64 not in received_chunks:
            try:
                ev = await asyncio.wait_for(sink.get(), timeout=0.2)
                if ev.event_type == EventType.TTS_AUDIO and not ev.payload.final:
                    received_chunks.append(ev.payload.chunk_b64)
            except TimeoutError:
                continue

        assert turn2_b64 in received_chunks
    finally:
        await adapter.close()
        srv.close()
        await srv.wait_closed()
