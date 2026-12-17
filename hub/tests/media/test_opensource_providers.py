"""跨平台开源语音引擎、真实播报闭环与静态 MCP Bearer 令牌单元测试。"""

from __future__ import annotations

import math
import platform
import shutil
import struct
from pathlib import Path
from typing import Any

import httpx
import pytest

from botbod_hub.config import load_config
from botbod_hub.core.hub_core import HubCore
from botbod_hub.core.models import (
    ApprovalAck,
    CancelAck,
    DispatchAck,
    HealthStatus,
    OutboundEvent,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_envelope, validate_bbp_envelope
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator
from botbod_hub.mcp_server.auth import JwtTokenVerifier, extract_bot_id
from botbod_hub.media import (
    EngineRegistry,
    FasterWhisperSttEngine,
    MediaConfig,
    MediaErrorCode,
    MediaPipeline,
    MediaPipelineError,
    OpenAiCompatibleSttEngine,
    OpenAiCompatibleTtsEngine,
    SystemLocalTtsEngine,
    compute_rms_pcm16le,
    sanitize_tts_text,
)
from botbod_hub.media.codecs.wav import WavCodecPlugin, pack_pcm16_to_wav
from botbod_hub.media.models import AudioInfo, PcmAudio, SynthesizedAudio, TtsTextValidation


def _make_sine_pcm16le(freq_hz: float = 440.0, duration_s: float = 0.2, sr: int = 16000) -> bytes:
    total = int(duration_s * sr)
    samples = [
        int(12000 * math.sin(2.0 * math.pi * freq_hz * idx / float(sr))) for idx in range(total)
    ]
    return struct.pack(f"<{total}h", *samples)


class _TextOnlyBotAdapter:
    """仅返回纯文本回复的模拟外部 Bot 适配器（验证中枢自动语音朗读闭环）。"""

    bot_id: str = "text-bot"

    def __init__(self) -> None:
        self._sinks: list[Any] = []

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status="ok", latency_ms=1.0, detail="ok")

    async def dispatch_turn(self, turn_ctx: Any) -> DispatchAck:
        _ = turn_ctx
        return DispatchAck(accepted=True, task_id="task-text-1", status="queued")

    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(task_id=task_id, cancelled=True, final_state="cancelled")

    async def submit_approval(self, approval_id: str, decision: Any) -> ApprovalAck:
        _ = decision
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> Any:
        _ = session
        raise NotImplementedError

    async def push_text_reply(self, *, node_id: str, session_id: str, text: str) -> None:
        for sink in self._sinks:
            await sink.emit(
                OutboundEvent(
                    event_type="text_delta",
                    bot_id=self.bot_id,
                    session_id=session_id,
                    task_id="task-text-1",
                    node_id=node_id,
                    payload={"text": text, "final": True},
                )
            )
            await sink.emit(
                OutboundEvent(
                    event_type="task_done",
                    bot_id=self.bot_id,
                    session_id=session_id,
                    task_id="task-text-1",
                    node_id=node_id,
                    payload={"final_state": "completed", "summary_text": text},
                )
            )


class _FakeRealTtsEngine:
    """模拟真实 TTS 引擎（非测试桩），输出合法 16kHz WAV 并记录合成调用次数。"""

    engine_id: str = "fake-real-tts"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        self.calls.append(
            {
                "text": validation.cleaned_text,
                "output_format": output_format,
                "sample_rate_hz": sample_rate_hz,
                "voice_id": voice_id,
            }
        )
        pcm = _make_sine_pcm16le(523.0, duration_s=0.15, sr=sample_rate_hz)
        wav = pack_pcm16_to_wav(pcm, sample_rate_hz=sample_rate_hz, channels=1)
        return SynthesizedAudio(
            audio_bytes=wav,
            mime_type="audio/wav",
            codec="wav",
            engine_id=self.engine_id,
            voice_id=voice_id or "zh-CN-XiaoxiaoNeural",
            sample_rate_hz=sample_rate_hz,
            duration_ms=150,
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


async def test_openai_compatible_stt_and_tts_engines() -> None:
    """OpenAI 兼容引擎应能封装裸 PCM 为 WAV 上传转写，并解析兼容接口返回的 WAV 语音。"""
    sample_pcm = _make_sine_pcm16le(440.0, duration_s=0.1, sr=16000)
    sample_wav = pack_pcm16_to_wav(sample_pcm, sample_rate_hz=16000, channels=1)
    captured_headers: list[dict[str, str]] = []
    captured_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_paths.append(request.url.path)
        captured_headers.append(dict(request.headers))
        if request.url.path.endswith("/audio/transcriptions"):
            assert b"RIFF" in request.content
            assert b"WAVE" in request.content
            return httpx.Response(200, json={"text": "帮我看看今天日程"})
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=sample_wav, headers={"content-type": "audio/wav"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        stt = OpenAiCompatibleSttEngine(
            api_base="http://127.0.0.1:8000/v1",
            api_key="tok-stt-demo",
            model="whisper-small",
            default_language="zh",
            client=client,
        )
        pcm = PcmAudio(pcm_bytes=sample_pcm, sample_rate_hz=16000, channels=1)
        info = AudioInfo(
            codec="pcm16le",
            mime_type="audio/pcm",
            sample_rate_hz=16000,
            channels=1,
            byte_length=len(sample_pcm),
            duration_ms=100.0,
            sha256="a" * 64,
        )
        res = await stt.transcribe(
            audio_bytes=sample_pcm,
            mime_type="audio/pcm",
            pcm=pcm,
            audio_info=info,
        )
        assert res.text == "帮我看看今天日程"
        assert captured_headers[0]["authorization"] == "Bearer tok-stt-demo"

        tts = OpenAiCompatibleTtsEngine(
            api_base="http://127.0.0.1:8000/v1",
            api_key="tok-tts-demo",
            model="kokoro-v1",
            default_voice_id="zf_xiaobei",
            client=client,
        )
        val = sanitize_tts_text("今天下午三点有评审会")
        syn = await tts.synthesize(validation=val, output_format="wav", sample_rate_hz=16000)
        assert syn.mime_type == "audio/wav"
        unpacked = WavCodecPlugin().decode(syn.audio_bytes)
        assert unpacked.sample_rate_hz == 16000
        assert unpacked.channels == 1
        assert len(unpacked.pcm_bytes) == len(sample_pcm)
        assert captured_paths == ["/v1/audio/transcriptions", "/v1/audio/speech"]


async def test_faster_whisper_missing_or_mock_model() -> None:
    """FasterWhisperSttEngine 注入模型对象应正常转写中文。"""

    class _Seg:
        def __init__(self, text: str) -> None:
            self.text = text

    class _Info:
        language = "zh"

    class _FakeModel:
        def transcribe(self, audio_in: Any, **kwargs: Any) -> tuple[list[_Seg], _Info]:
            if isinstance(audio_in, str):
                assert Path(audio_in).is_file()
            else:
                assert len(audio_in) == 1600
            assert kwargs.get("language") == "zh"
            return [_Seg("打开"), _Seg("客厅灯光")], _Info()

    engine = FasterWhisperSttEngine(model_size="small", default_language="zh")
    engine._model = _FakeModel()
    pcm_bytes = _make_sine_pcm16le(440.0, duration_s=0.1, sr=16000)
    res = await engine.transcribe(
        audio_bytes=pcm_bytes,
        mime_type="audio/pcm",
        pcm=PcmAudio(pcm_bytes=pcm_bytes, sample_rate_hz=16000, channels=1),
        audio_info=AudioInfo(
            codec="pcm16le",
            mime_type="audio/pcm",
            sample_rate_hz=16000,
            channels=1,
            byte_length=len(pcm_bytes),
            duration_ms=100.0,
            sha256="c" * 64,
        ),
    )
    assert res.text == "打开客厅灯光"
    assert res.language == "zh"


async def test_media_config_env_wiring_registers_opensource_engines() -> None:
    """环境变量选择开源语音引擎后，EngineRegistry 应自动激活对应真实引擎。"""
    cfg = MediaConfig.from_hub_config(
        None,
        env={
            "BOTBOD_MEDIA_STUB_MODE": "false",
            "BOTBOD_STT_ENGINE": "faster-whisper",
            "BOTBOD_TTS_ENGINE": "system-local",
            "BOTBOD_AUTO_TTS_ON_BOT_REPLY": "true",
            "BOTBOD_WHISPER_MODEL": "base",
        },
    )
    assert cfg.stub_enabled is False
    assert cfg.auto_tts_on_bot_reply is True
    reg = EngineRegistry.from_media_config(cfg)
    assert isinstance(reg.get_stt(), FasterWhisperSttEngine)
    assert isinstance(reg.get_tts(), SystemLocalTtsEngine)


@pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("say") is None,
    reason="仅在带原生 say 的 macOS 环境验证系统离线中文合成",
)
async def test_system_local_tts_macos_produces_real_16k_wav() -> None:
    """在 macOS 宿主机上 SystemLocalTtsEngine 应直接产出非静音 16kHz 单声道 WAV。"""
    engine = SystemLocalTtsEngine(default_voice_id="Tingting")
    val = sanitize_tts_text("你好，我是微雪终端")
    syn = await engine.synthesize(validation=val, output_format="wav", sample_rate_hz=16000)
    assert syn.mime_type == "audio/wav"
    assert syn.voice_id == "Tingting"
    pcm = WavCodecPlugin().decode(syn.audio_bytes)
    assert pcm.sample_rate_hz == 16000
    assert pcm.channels == 1
    assert len(pcm.pcm_bytes) > 8000
    assert compute_rms_pcm16le(pcm.pcm_bytes, channels=1) > 0.005

    # 切本地引擎保留云端音色名（zh-CN-XiaoxiaoNeural）时，必须命中普通话 Tingting
    engine_cloud_voice = SystemLocalTtsEngine(default_voice_id="zh-CN-XiaoxiaoNeural")
    syn2 = await engine_cloud_voice.synthesize(
        validation=val, output_format="wav", sample_rate_hz=16000
    )
    assert syn2.voice_id == "Tingting"


async def test_mcp_speak_real_tts_single_synth_with_subtitle_and_auto_reply_tts(
    tmp_path: Path,
) -> None:
    """真实 TTS 激活时：mcp_speak 只合成一次 16kHz WAV 并下发字幕；纯文字 Bot 回复自动朗读。"""
    cfg = load_config(
        env={},
        overrides={
            "db_path": tmp_path / "hub.db",
            "audit_ledger_path": tmp_path / "audit.jsonl",
            "plugins_dir": tmp_path / "empty_plugins",
            "media_stub_mode": "disabled",
        },
    )
    fake_tts = _FakeRealTtsEngine()
    media_cfg = MediaConfig.from_hub_config(
        cfg,
        env={"BOTBOD_AUTO_TTS_ON_BOT_REPLY": "true", "BOTBOD_MEDIA_STUB_MODE": "false"},
    )
    reg = EngineRegistry(default_tts_id=fake_tts.engine_id)
    reg.register_tts(fake_tts, activate=True)
    media = MediaPipeline(config=media_cfg, engines=reg)

    core = HubCore(cfg, media=media)
    bot = _TextOnlyBotAdapter()
    core.router.register_adapter("text-bot", bot, make_default=True)
    await core.startup()
    try:
        sent_json: list[dict[str, Any]] = []
        sent_bytes: list[bytes] = []
        seq_counter = 0

        def _next_seq() -> int:
            nonlocal seq_counter
            val = seq_counter
            seq_counter += 1
            return val

        sub_holder: list[Any] = []

        async def _on_reg(nid: str) -> None:
            sub_holder.append(core.subscribe_events(node_id=nid))

        async def _send_json(obj: dict[str, Any]) -> None:
            sent_json.append(obj)

        async def _send_bytes(data: bytes) -> None:
            sent_bytes.append(data)

        translator = BbpLiteTranslator(
            core=core,
            auth_device_id="bb-175c-test",
            send_json=_send_json,
            send_bytes=_send_bytes,
            next_seq=_next_seq,
            on_registered=_on_reg,
        )
        await translator.handle_inbound_envelope(
            build_bbp_envelope(
                "device.manifest",
                {
                    "node_id": "bb-175c-test",
                    "model_id": "waveshare-s3-175c",
                    "display_name": "微雪 1.75C",
                    "firmware_version": "0.2.0",
                    "active_bot_id": "text-bot",
                    "audio": {"codecs": ["pcm16le"], "sample_rates": [16000], "frame_ms": 20},
                    "screen": {"has_screen": True, "shape": "round", "width": 466, "height": 466},
                    "capabilities": {
                        "buttons": True,
                        "sensors": True,
                        "camera": False,
                        "offline_queue": False,
                    },
                },
                seq=0,
            )
        )
        sub = sub_holder[0]
        while sub.qsize > 0:
            await translator.handle_outbound_event(await sub.get(timeout=0.5))

        # 1. mcp_speak：只调用 1 次合成，输出 16kHz WAV，并同时下发 turn.delta 字幕与二进制 PCM 帧
        res = await core.mcp_speak(node_id="bb-175c-test", bot_id="text-bot", text="测试真实播报")
        assert res["delivered"] is True
        assert len(fake_tts.calls) == 1
        assert fake_tts.calls[0]["output_format"] == "wav"
        assert fake_tts.calls[0]["sample_rate_hz"] == 16000

        while sub.qsize > 0:
            await translator.handle_outbound_event(await sub.get(timeout=0.5))
        deltas = [m for m in sent_json if m["type"] == "turn.delta"]
        assert len(deltas) == 1
        validate_bbp_envelope(deltas[0])
        assert deltas[0]["payload"]["text_delta"] == "测试真实播报"
        assert len(sent_bytes) >= 1

        # 2. 纯文字 Bot 回复：task_done 时自动触发第 2 次语音合成并下发二进制 PCM 帧
        sent_bytes.clear()
        await bot.push_text_reply(
            node_id="bb-175c-test",
            session_id="sess-bb-175c-test-text-bot",
            text="你的邮件已经整理完毕",
        )
        while sub.qsize > 0:
            await translator.handle_outbound_event(await sub.get(timeout=0.5))
        assert len(fake_tts.calls) == 2
        assert fake_tts.calls[1]["text"] == "你的邮件已经整理完毕"
        assert len(sent_bytes) >= 1
    finally:
        await core.shutdown()


async def test_mcp_static_bearer_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """通过 BOTBOD_MCP_BEARER_TOKEN 环境变量配置的静态令牌应直接通过远端 MCP 鉴权。"""
    monkeypatch.setenv("BOTBOD_MCP_BEARER_TOKEN", "bb-mcp-static-token-demo-123456")
    monkeypatch.setenv("BOTBOD_MCP_BEARER_BOT_ID", "grok-bot")
    cfg = load_config(env={})
    verifier = JwtTokenVerifier.from_hub_config(cfg)
    assert verifier.has_verification_material is True

    token = await verifier.verify_token("bb-mcp-static-token-demo-123456")
    assert token is not None
    assert extract_bot_id(token) == "grok-bot"
    assert await verifier.verify_token("wrong-token") is None


async def test_faster_whisper_unavailable_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """未安装 faster-whisper 时应抛出明确 503 安装引导异常。"""
    import builtins

    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "faster_whisper":
            raise ImportError("no faster_whisper")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    engine = FasterWhisperSttEngine()
    pcm_bytes = _make_sine_pcm16le(440.0, duration_s=0.05, sr=16000)
    with pytest.raises(MediaPipelineError) as exc_info:
        await engine.transcribe(
            audio_bytes=pcm_bytes,
            mime_type="audio/pcm",
            pcm=PcmAudio(pcm_bytes=pcm_bytes, sample_rate_hz=16000, channels=1),
            audio_info=AudioInfo(
                codec="pcm16le",
                mime_type="audio/pcm",
                sample_rate_hz=16000,
                channels=1,
                byte_length=len(pcm_bytes),
                duration_ms=50.0,
                sha256="e" * 64,
            ),
        )
    assert exc_info.value.code == MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE
    assert "faster-whisper" in exc_info.value.message
