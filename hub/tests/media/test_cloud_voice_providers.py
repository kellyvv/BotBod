"""2026 四大主流云端语音引擎（Google Gemini / 阿里云百炼 / OpenAI / xAI）全链路单元测试。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.media.codecs.wav import WavCodecPlugin, pack_pcm16_to_wav
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.errors import MediaPipelineError
from botbod_hub.media.pipeline import MediaPipeline


def _sample_wav_16k() -> bytes:
    # 生成 200ms 16kHz 单声道静音/微弱正弦兼容测试 WAV
    pcm = b"\x10\x00\xf0\xff" * 800
    return pack_pcm16_to_wav(pcm, sample_rate_hz=16000, channels=1)


def _sample_pcm_24k() -> bytes:
    return b"\x20\x00\xe0\xff" * 1200


@pytest.mark.asyncio
async def test_gemini_single_key_stt_and_tts_latest_models() -> None:
    """验证 Google Gemini 单 Key 驱动 gemini-3.5-transcribe 与 gemini-3.8-flash-lite-tts。"""
    seen: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        assert request.headers.get("x-goog-api-key") == "test-gemini-single-key"
        assert "key=" not in str(request.url)

        if "gemini-3.5-transcribe:generateContent" in str(request.url):
            parts = body["contents"][0]["parts"]
            inline = parts[1]["inlineData"]
            assert inline["mimeType"] == "audio/wav"
            assert base64.b64decode(inline["data"]).startswith(b"RIFF")
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": "帮我看一下我最新的邮件"}]}}
                    ]
                },
            )

        if "gemini-3.8-flash-lite-tts:generateContent" in str(request.url):
            gen_cfg = body["generationConfig"]
            assert gen_cfg["responseModalities"] == ["AUDIO"]
            voice_cfg = gen_cfg["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]
            assert voice_cfg["voiceName"] == "Kore"
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/L16;codec=pcm;rate=24000",
                                            "data": base64.b64encode(_sample_pcm_24k()).decode(
                                                "ascii"
                                            ),
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )

        return httpx.Response(404, json={"error": "unexpected url"})

    cfg = MediaConfig.from_hub_config(
        env={
            "BOTBOD_MEDIA_STUB_MODE": "disabled",
            "BOTBOD_STT_ENGINE": "gemini",
            "BOTBOD_TTS_ENGINE": "gemini",
            "BOTBOD_MEDIA_API_KEY": "test-gemini-single-key",
            "BOTBOD_STT_LANGUAGE": "zh",
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pipeline = MediaPipeline(config=cfg, http_client=client)
        tr = await pipeline.transcribe(_sample_wav_16k(), mime_type="audio/wav")
        assert tr.text == "帮我看一下我最新的邮件"
        assert tr.engine_id == "gemini"

        syn = await pipeline.synthesize("邮件已查到", output_format="wav", sample_rate_hz=16000)
        assert syn.engine_id == "gemini"
        assert syn.voice_id == "Kore"
        assert syn.audio_bytes.startswith(b"RIFF")
        decoded = WavCodecPlugin().decode(syn.audio_bytes)
        assert decoded.sample_rate_hz == 16000
        assert decoded.channels == 1

    assert len(seen) == 2


@pytest.mark.asyncio
async def test_aliyun_bailian_dashscope_stt_and_tts_latest_models() -> None:
    """验证阿里云百炼（通义）单 Key 驱动 qwen-audio-3.1-asr-flash-message 与 tts-flash。"""
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers.get("authorization") == "Bearer test-dashscope-key"
        body = json.loads(request.content.decode("utf-8"))

        if request.url.path.endswith("/services/aigc/multimodal-generation/generation"):
            assert body["model"] == "qwen-audio-3.1-asr-flash-message"
            audio_part = body["input"]["messages"][0]["content"][0]["input_audio"]["data"]
            assert audio_part.startswith("data:audio/wav;base64,")
            return httpx.Response(
                200,
                json={
                    "output": {
                        "choices": [
                            {"message": {"content": [{"text": "今天北京天气怎么样"}]}}
                        ]
                    }
                },
            )

        if request.url.path.endswith("/services/audio/tts/SpeechSynthesizer"):
            assert body["model"] == "qwen-audio-3.1-tts-flash"
            assert body["input"]["voice"] == "longanhuan_v3.1"
            return httpx.Response(
                200,
                content=_sample_wav_16k(),
                headers={"content-type": "audio/wav"},
            )

        return httpx.Response(404)

    cfg = MediaConfig.from_hub_config(
        env={
            "BOTBOD_MEDIA_STUB_MODE": "disabled",
            "BOTBOD_STT_ENGINE": "aliyun-bailian",
            "BOTBOD_TTS_ENGINE": "aliyun-bailian",
            "BOTBOD_MEDIA_API_KEY": "test-dashscope-key",
            "BOTBOD_STT_LANGUAGE": "zh",
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pipeline = MediaPipeline(config=cfg, http_client=client)
        tr = await pipeline.transcribe(_sample_wav_16k(), mime_type="audio/wav")
        assert tr.text == "今天北京天气怎么样"
        assert tr.engine_id == "aliyun-bailian"

        syn = await pipeline.synthesize("今天晴朗舒适", output_format="wav", sample_rate_hz=16000)
        assert syn.engine_id == "aliyun-bailian"
        assert syn.voice_id == "longanhuan_v3.1"
        assert syn.audio_bytes.startswith(b"RIFF")

    assert len(seen_urls) == 2


@pytest.mark.asyncio
async def test_openai_direct_single_key_defaults_to_latest_models() -> None:
    """验证 OpenAI 直连预设仅填单 Key 时自动路由到官方基址及 gpt-transcribe / marin。"""
    seen: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-openai-key"
        seen.append({"url": str(request.url)})
        if str(request.url) == "https://api.openai.com/v1/audio/transcriptions":
            assert b"gpt-transcribe" in request.content
            return httpx.Response(200, json={"text": "查看日程", "language": "zh"})
        if str(request.url) == "https://api.openai.com/v1/audio/speech":
            body = json.loads(request.content.decode("utf-8"))
            assert body["model"] == "gpt-4o-mini-tts"
            assert body["voice"] == "marin"
            return httpx.Response(
                200,
                content=_sample_wav_16k(),
                headers={"content-type": "audio/wav"},
            )
        return httpx.Response(404)

    cfg = MediaConfig.from_hub_config(
        env={
            "BOTBOD_MEDIA_STUB_MODE": "disabled",
            "BOTBOD_STT_ENGINE": "openai",
            "BOTBOD_TTS_ENGINE": "openai",
            "BOTBOD_MEDIA_API_KEY": "test-openai-key",
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pipeline = MediaPipeline(config=cfg, http_client=client)
        tr = await pipeline.transcribe(_sample_wav_16k(), mime_type="audio/wav")
        assert tr.text == "查看日程"

        syn = await pipeline.synthesize(
            "下午三点有评审会",
            output_format="wav",
            sample_rate_hz=16000,
        )
        assert syn.voice_id == "marin"
        assert syn.audio_bytes.startswith(b"RIFF")

    assert len(seen) == 2


@pytest.mark.asyncio
async def test_xai_grok_voice_single_key_stt_and_tts() -> None:
    """验证 xAI Grok Voice 单 Key 驱动 /v1/stt (grok-voice-transcribe-2.0) 与 /v1/tts (eve)。"""

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-xai-key"
        if str(request.url) == "https://api.x.ai/v1/stt":
            assert b"grok-voice-transcribe-2.0" in request.content
            return httpx.Response(200, json={"text": "打开桌面灯光", "language": "zh"})
        if str(request.url) == "https://api.x.ai/v1/tts":
            body = json.loads(request.content.decode("utf-8"))
            assert body["voice_id"] == "eve"
            assert body["text"] == "已为您打开灯光"
            return httpx.Response(
                200,
                content=_sample_wav_16k(),
                headers={"content-type": "audio/wav"},
            )
        return httpx.Response(404)

    cfg = MediaConfig.from_hub_config(
        env={
            "BOTBOD_MEDIA_STUB_MODE": "disabled",
            "BOTBOD_STT_ENGINE": "xai",
            "BOTBOD_TTS_ENGINE": "xai",
            "BOTBOD_MEDIA_API_KEY": "test-xai-key",
            "BOTBOD_STT_LANGUAGE": "zh",
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        pipeline = MediaPipeline(config=cfg, http_client=client)
        tr = await pipeline.transcribe(_sample_wav_16k(), mime_type="audio/wav")
        assert tr.text == "打开桌面灯光"
        assert tr.engine_id == "xai"

        syn = await pipeline.synthesize("已为您打开灯光", output_format="wav", sample_rate_hz=16000)
        assert syn.engine_id == "xai"
        assert syn.voice_id == "eve"
        assert syn.audio_bytes.startswith(b"RIFF")


@pytest.mark.asyncio
async def test_cloud_provider_missing_key_fails_closed() -> None:
    """未配置 API Key 时云端引擎必须清晰报错而非发起匿名请求。"""
    cfg = MediaConfig.from_hub_config(
        env={
            "BOTBOD_MEDIA_STUB_MODE": "disabled",
            "BOTBOD_STT_ENGINE": "gemini",
            "BOTBOD_TTS_ENGINE": "xai",
        }
    )
    pipeline = MediaPipeline(config=cfg)
    with pytest.raises(MediaPipelineError, match="未配置 API 密钥"):
        await pipeline.transcribe(_sample_wav_16k(), mime_type="audio/wav")
    with pytest.raises(MediaPipelineError, match="未配置 API 密钥"):
        await pipeline.synthesize("测试", output_format="wav", sample_rate_hz=16000)


def test_console_media_api_single_key_presets_and_hot_reload(tmp_path: Path) -> None:
    """验证控制台 /api/console/media 暴露 4 家 2026 预设并支持单 Key 热切换且不回显密钥。"""
    base_cfg = HubConfig(
        http_host="0.0.0.0",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit-ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    app = create_app(cfg, mount_mcp=True, mount_console=True)
    with TestClient(app) as client:
        init_r = client.post(
            "/api/console/bootstrap/init",
            json={
                "hub_name": "云端语音测试中枢",
                "admin_password": "test-console-passphrase",
                "network_mode": "lan",
                "public_base_url": "",
            },
        )
        assert init_r.status_code == 200
        csrf = init_r.cookies.get("botbod_csrf") or init_r.json().get("csrf_token", "")

        m0 = client.get("/api/console/media")
        assert m0.status_code == 200
        presets = m0.json().get("cloud_presets", {})
        assert set(presets.keys()) == {"gemini", "aliyun-bailian", "openai", "xai"}

        upd = client.put(
            "/api/console/media",
            headers={"X-BotBod-CSRF": csrf},
            json={
                "stt_engine": "aliyun-bailian",
                "tts_engine": "aliyun-bailian",
                "stt_model": "qwen-audio-3.1-asr-flash-message",
                "tts_model": "qwen-audio-3.1-tts-flash",
                "tts_voice": "longanhuan_v3.1",
                "api_key": "sk-secret-dashscope-demo-key",
                "auto_tts_on_bot_reply": True,
            },
        )
        assert upd.status_code == 200, upd.text
        assert "sk-secret-dashscope-demo-key" not in upd.text
        media_view = upd.json()["media"]
        assert media_view["stt_engine"] == "aliyun-bailian"
        assert media_view["tts_engine"] == "aliyun-bailian"
        assert media_view["api_key_configured"] is True
        assert media_view["stt_api_key_configured"] is True
        assert media_view["tts_api_key_configured"] is True
        assert media_view["capabilities"]["active_stt_engine"] == "aliyun-bailian"
        assert media_view["capabilities"]["active_tts_engine"] == "aliyun-bailian"
