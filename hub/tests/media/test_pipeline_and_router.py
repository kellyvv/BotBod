"""MediaPipeline 对抗边界、线程卸载防阻塞、FastAPI 路由闭环与单向依赖检查测试。"""

from __future__ import annotations

import ast
import asyncio
import base64
import math
import struct
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from botbod_hub.config import HubConfig
from botbod_hub.media import (
    MAX_TTS_TEXT_BYTES,
    MAX_VOICE_BYTES,
    MediaErrorCode,
    MediaPipeline,
    MediaPipelineError,
    create_media_router,
    sanitize_tts_text,
)
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav


def _wav_bytes(freq_hz: float = 440.0) -> bytes:
    samples = [int(8000 * math.sin(2.0 * math.pi * freq_hz * i / 16000)) for i in range(1600)]
    return pack_pcm16_to_wav(struct.pack("<1600h", *samples), sample_rate_hz=16000, channels=1)


async def test_media_router_full_http_contract_and_adversarial_boundaries() -> None:
    """闭环验证 /api/media/stt、/api/media/tts 与 /api/voice/tts-stream 全部正反例。"""
    pipeline = MediaPipeline.from_hub_config(
        HubConfig(extra_sections={"media": {"engine": "stub-engine-alpha"}}),
        env={},
    )
    app = FastAPI()
    app.include_router(create_media_router(pipeline))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. 合法 WAV 上传转写
        ok_wav = _wav_bytes(440.0)
        r_wav = await client.post(
            "/api/media/stt",
            content=ok_wav,
            headers={"Content-Type": "audio/wav"},
        )
        assert r_wav.status_code == 200
        assert r_wav.json()["text"] == "发送周报邮件"
        assert r_wav.json()["engine"] == "stub-engine-alpha"

        # 2. JSON Base64 形式 STT
        r_json = await client.post(
            "/api/media/stt",
            json={
                "audio_b64": base64.b64encode(ok_wav).decode("ascii"),
                "mime_type": "audio/wav",
                "sample_rate": 16000,
            },
        )
        assert r_json.status_code == 200
        assert r_json.json()["text"] == "发送周报邮件"

        # 3. 合法 SBC 块上传
        r_sbc = await client.post(
            "/api/media/stt",
            content=b"\x9c\x31\x20\xaa" + (b"\x55" * 60),
            headers={"Content-Type": "audio/sbc"},
        )
        assert r_sbc.status_code == 200
        assert "text" in r_sbc.json()

        # 4. 损坏 RIFF 头返 400 且后续正常 WAV 依然 200
        r_bad_wav = await client.post(
            "/api/media/stt",
            content=b"RIFF_CORRUPT_HEADER",
            headers={"Content-Type": "audio/wav"},
        )
        assert r_bad_wav.status_code == 400
        assert r_bad_wav.json()["error"] == "INVALID_AUDIO_PAYLOAD"

        r_recover = await client.post(
            "/api/media/stt",
            content=ok_wav,
            headers={"Content-Type": "audio/wav"},
        )
        assert r_recover.status_code == 200

        # 5. 0 字节与 2 MiB + 1 拒绝
        r_empty = await client.post(
            "/api/media/stt",
            content=b"",
            headers={"Content-Type": "audio/pcm"},
        )
        assert r_empty.status_code == 400
        assert r_empty.json()["error"] == "EMPTY_AUDIO_PAYLOAD"

        r_big = await client.post(
            "/api/media/stt",
            content=b"\x01" * (MAX_VOICE_BYTES + 1),
            headers={"Content-Type": "audio/pcm"},
        )
        assert r_big.status_code == 413
        assert r_big.json()["error"] == "PAYLOAD_TOO_LARGE"

        # 6. 未知 MIME 返回 415
        r_unknown = await client.post(
            "/api/media/stt",
            content=b"\x01\x02\x03\x04",
            headers={"Content-Type": "audio/x-unknown-codec"},
        )
        assert r_unknown.status_code == 415
        assert r_unknown.json()["error"] == "UNSUPPORTED_MEDIA_TYPE"

        # 7. TTS 超 16384 UTF-8 字节返回 422 TTS_TEXT_TOO_LONG
        r_long_tts = await client.post(
            "/api/media/tts",
            json={"text": "A" * (MAX_TTS_TEXT_BYTES + 1), "format": "wav"},
        )
        assert r_long_tts.status_code in {400, 422}
        assert r_long_tts.json()["error"] == "TTS_TEXT_TOO_LONG"

        # 8. TTS 嵌入式控制符清洗与引擎响应头验证
        r_clean_tts = await client.post(
            "/api/media/tts",
            json={"text": "安全\x00过滤\x1b完毕", "format": "mp3", "sample_rate": 24000},
        )
        assert r_clean_tts.status_code == 200
        assert r_clean_tts.content[:2] in {b"\xff\xfb", b"\xff\xf3"}
        assert r_clean_tts.headers["x-tts-engine"] == "stub-engine-alpha"
        expected_sanitized_len = len("安全过滤完毕".encode())
        assert int(r_clean_tts.headers["x-tts-sanitized-text-bytes"]) == expected_sanitized_len

        # 9. 不存在 message_id 返回 404 TTS_MESSAGE_NOT_FOUND
        r_404 = await client.get(
            "/api/voice/tts-stream",
            params={"message_id": "nonexistent-tts-msg-9999"},
        )
        assert r_404.status_code == 404
        assert r_404.json()["error"] == "TTS_MESSAGE_NOT_FOUND"

        # 10. 流式 TTS 存储消费（/api/voice/tts-stream 与 /voice/tts-stream）
        await pipeline.synthesize_to_store(
            "msg-stream-ok",
            "播报确认成功",
            output_format="mp3",
            sample_rate_hz=24000,
            wait_for_completion=True,
        )
        r_stream = await client.get(
            "/api/voice/tts-stream",
            params={"message_id": "msg-stream-ok"},
        )
        assert r_stream.status_code == 200
        assert r_stream.headers["content-type"].startswith("audio/mpeg")
        assert r_stream.headers["x-tts-engine"] == "stub-engine-alpha"
        assert r_stream.content[:2] in {b"\xff\xfb", b"\xff\xf3"}

        r_fallback = await client.get(
            "/voice/tts-stream",
            params={"message_id": "msg-stream-ok"},
        )
        assert r_fallback.status_code == 200


async def test_router_malformed_surrogate_sample_rate_and_control_char_budget() -> None:
    """验证孤立代理项、TTS/STT 非法或非标量采样率绝不返回 500，且控制字符计入原始字节上限。"""
    # 1. 控制字符计入原始长度上限（先算 raw UTF-8 字节再剥离）
    raw_over_with_ctrl = ("\x00" * 200) + ("A" * (MAX_TTS_TEXT_BYTES - 84))
    assert len(raw_over_with_ctrl.encode("utf-8")) > MAX_TTS_TEXT_BYTES
    with pytest.raises(MediaPipelineError) as ctrl_exc:
        sanitize_tts_text(raw_over_with_ctrl)
    assert ctrl_exc.value.code == MediaErrorCode.TTS_TEXT_TOO_LONG

    # 孤立代理项直接在清洗器层面抛出 INVALID_TTS_TEXT
    with pytest.raises(MediaPipelineError) as sur_exc:
        sanitize_tts_text("hello\ud800world")
    assert sur_exc.value.code == MediaErrorCode.INVALID_TTS_TEXT

    pipeline = MediaPipeline.from_hub_config(None, env={})
    app = FastAPI()
    app.include_router(create_media_router(pipeline))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 2. HTTP 传入含 JSON 孤立代理项请求必须返回 400 INVALID_TTS_TEXT
        r_sur = await client.post(
            "/api/media/tts",
            content=b'{"text": "hello\\ud800world", "format": "wav"}',
            headers={"Content-Type": "application/json"},
        )
        assert r_sur.status_code == 400
        assert r_sur.json()["error"] == "INVALID_TTS_TEXT"

        # 3. TTS 采样率 0、负数、越界、布尔、数组、浮点及非法文本类型全部返回 400/422 绝不 500
        for bad_tts_payload in (
            {"text": "hi", "format": "wav", "sample_rate": 0},
            {"text": "hi", "format": "wav", "sample_rate": -16000},
            {"text": "hi", "format": "wav", "sample_rate": 4000},
            {"text": "hi", "format": "wav", "sample_rate": 384000},
            {"text": "hi", "format": "wav", "sample_rate": True},
            {"text": "hi", "format": "wav", "sample_rate": []},
            {"text": "hi", "format": "wav", "sample_rate": 16000.5},
            {"text": 123, "format": "wav", "sample_rate": 16000},
            {"text": "hi", "format": "wav", "voice_id": ["alloy"]},
        ):
            r_bad = await client.post("/api/media/tts", json=bad_tts_payload)
            assert r_bad.status_code in {400, 422}
            assert "error" in r_bad.json()

        # 4. STT JSON 非标量采样率、布尔及非法查询参数返回 400 绝不 500
        ok_b64 = base64.b64encode(_wav_bytes(440.0)).decode("ascii")
        for bad_stt_payload in (
            {"audio_b64": ok_b64, "sample_rate": []},
            {"audio_b64": ok_b64, "sample_rate": True},
            {"audio_b64": ok_b64, "sample_rate": 4000},
            {"audio_b64": ok_b64, "mime_type": 999},
        ):
            r_bad_stt = await client.post("/api/media/stt", json=bad_stt_payload)
            assert r_bad_stt.status_code == 400
            assert r_bad_stt.json()["error"] == "INVALID_AUDIO_PAYLOAD"

        r_bad_query = await client.post(
            "/api/media/stt",
            params={"sample_rate": "not_an_int"},
            content=_wav_bytes(440.0),
            headers={"Content-Type": "audio/wav"},
        )
        assert r_bad_query.status_code == 400


async def test_large_payload_offload_does_not_block_event_loop() -> None:
    """接近 2 MiB 的 PCM、MP3 与 LC3 处理不得阻塞事件循环，心跳调度抖动 < 20 ms。"""
    pipeline = MediaPipeline.from_hub_config(None, env={})
    # 约 1.8 MiB 的合法 48kHz PCM16LE 载荷
    big_pcm = b"\x00\x10" * 900_000
    # 约 2 MiB 的合法 44.1kHz MP3 载荷（MPEG-1 128kbps 每帧 417B）
    mp3_frame = bytes((0xFF, 0xFB, 0x90, 0xC0)) + (b"\x00" * 413)
    big_mp3 = mp3_frame * 5000  # 2,085,000 B <= 2 MiB
    # 约 2 MiB 的合法 LC3 多帧流（每帧 40B）
    big_lc3 = b"\x5a" * (40 * 52_000)  # 2,080,000 B <= 2 MiB
    max_jitter_ms = 0.0
    stop_heartbeat = False

    async def _heartbeat() -> None:
        nonlocal max_jitter_ms
        while not stop_heartbeat:
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            jitter = (time.monotonic() - t0 - 0.01) * 1000.0
            if jitter > max_jitter_ms:
                max_jitter_ms = jitter

    hb_task = asyncio.create_task(_heartbeat())
    try:
        out = await pipeline.decode_audio(
            big_pcm,
            mime_type="audio/pcm",
            target_sample_rate_hz=16000,
        )
        assert len(out.pcm_bytes) > 0
        assert out.sample_rate_hz == 16000

        res_mp3 = await pipeline.transcribe(big_mp3, mime_type="audio/mpeg")
        assert res_mp3.byte_length == len(big_mp3)

        res_lc3 = await pipeline.transcribe(big_lc3, mime_type="audio/lc3")
        assert res_lc3.byte_length == len(big_lc3)
    finally:
        stop_heartbeat = True
        await hb_task

    assert max_jitter_ms < 20.0, f"事件循环心跳阻塞抖动过高: {max_jitter_ms:.2f} ms"


def test_media_package_strict_unidirectional_dependencies() -> None:
    """静态 AST 核查 media/ 绝不反向导入 security/registry/core/mcp_server/gateways。"""
    media_dir = Path(__file__).resolve().parents[2] / "src" / "botbod_hub" / "media"
    forbidden_prefixes = (
        "botbod_hub.security",
        "botbod_hub.registry",
        "botbod_hub.core",
        "botbod_hub.mcp_server",
        "botbod_hub.gateways",
        "botbod_hub.app",
    )
    for py_file in media_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"{py_file} 非法反向导入 {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"{py_file} 非法反向导入 {node.module}"
                )
