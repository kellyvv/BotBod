"""MediaConfig 优先级融合、多引擎热切换与 httpx.MockTransport 异步桥接测试。"""

from __future__ import annotations

import json
import math
import struct

import httpx
import pytest

from botbod_hub.config import HubConfig
from botbod_hub.media import (
    MAX_TTS_STREAM_BYTES,
    MediaConfig,
    MediaErrorCode,
    MediaPipeline,
    MediaPipelineError,
)
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav


def _sample_wav() -> bytes:
    samples = [int(8000 * math.sin(2.0 * math.pi * 440.0 * i / 16000)) for i in range(1600)]
    return pack_pcm16_to_wav(struct.pack("<1600h", *samples), sample_rate_hz=16000, channels=1)


def test_media_config_precedence_and_stub_url_derivation() -> None:
    """验证 显式参数 > 环境变量 > extra_sections['media'] > 默认值 与 stub_url 自动派生。"""
    hub_cfg = HubConfig(
        media_stub_mode="enabled",
        extra_sections={
            "media": {
                "engine": "cfg-engine",
                "stub_url": "http://127.0.0.1:19001/",
            }
        },
    )
    # 环境变量应覆盖 extra_sections 并由 stub_url 自动派生 stt_url/tts_url
    mc = MediaConfig.from_hub_config(
        hub_cfg,
        env={
            "BOTBOD_MEDIA_ENGINE": "env-engine",
            "BOTBOD_MEDIA_STUB_URL": "http://127.0.0.1:19002/",
        },
    )
    assert mc.engine == "env-engine"
    assert mc.stt_url == "http://127.0.0.1:19002/stt/transcribe"
    assert mc.tts_url == "http://127.0.0.1:19002/tts/synthesize"

    # 显式参数最高优先级
    mc_ov = MediaConfig.from_hub_config(
        hub_cfg,
        env={
            "BOTBOD_MEDIA_ENGINE": "env-engine",
            "BOTBOD_MEDIA_TMP_DIR": "var/custom-media-tmp",
        },
        overrides={"engine": "override-engine", "stt_url": "http://127.0.0.1:19999/custom"},
    )
    assert mc_ov.engine == "override-engine"
    assert mc_ov.stt_url == "http://127.0.0.1:19999/custom"
    assert str(mc_ov.tmp_dir) == "var/custom-media-tmp"

    # 布尔字符串 "false"/"0"/"no"/"off" 必须精确解析为 False（严禁 bool("false") == True）
    mc_bool_false = MediaConfig.from_hub_config(
        HubConfig(
            media_stub_mode="enabled",
            extra_sections={
                "media": {
                    "strict_sbc_crc": "false",
                    "strict_opus_dtx": "off",
                }
            },
        ),
        env={},
    )
    assert mc_bool_false.strict_sbc_crc is False
    assert mc_bool_false.strict_opus_dtx is False

    mc_bool_true = MediaConfig.from_hub_config(
        HubConfig(
            media_stub_mode="enabled",
            extra_sections={"media": {"strict_sbc_crc": "true", "strict_opus_dtx": "1"}},
        ),
        env={},
    )
    assert mc_bool_true.strict_sbc_crc is True
    assert mc_bool_true.strict_opus_dtx is True


async def test_media_stub_disabled_without_remote_url_returns_unavailable() -> None:
    """media_stub_mode='disabled' 且无远端 URL 时，不注册本地桩并准确返回 503。"""
    p_disabled = MediaPipeline.from_hub_config(
        HubConfig(media_stub_mode="disabled"),
        env={},
    )
    assert p_disabled.config.stub_enabled is False
    with pytest.raises(MediaPipelineError) as stt_exc:
        await p_disabled.transcribe(_sample_wav(), mime_type="audio/wav")
    assert stt_exc.value.code == MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE
    assert stt_exc.value.http_status == 503

    with pytest.raises(MediaPipelineError) as tts_exc:
        await p_disabled.synthesize("禁用桩测试", output_format="wav")
    assert tts_exc.value.code == MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE
    assert tts_exc.value.http_status == 503


async def test_local_engine_switch_changes_output_engine_and_fingerprint() -> None:
    """切换引擎标识后，输出 engine_id 与音频字节指纹均同步变化。"""
    p_alpha = MediaPipeline.from_hub_config(
        HubConfig(media_stub_mode="stub-alpha"),
        env={},
    )
    p_beta = MediaPipeline.from_hub_config(
        HubConfig(media_stub_mode="stub-beta"),
        env={},
    )

    tts_a = await p_alpha.synthesize("引擎切换测试", output_format="wav", sample_rate_hz=16000)
    tts_b = await p_beta.synthesize("引擎切换测试", output_format="wav", sample_rate_hz=16000)
    assert tts_a.engine_id == "stub-alpha"
    assert tts_b.engine_id == "stub-beta"
    assert tts_a.audio_bytes != tts_b.audio_bytes

    wav = _sample_wav()
    stt_a = await p_alpha.transcribe(wav, mime_type="audio/wav")
    stt_b = await p_beta.transcribe(wav, mime_type="audio/wav")
    assert stt_a.engine_id == "stub-alpha"
    assert stt_b.engine_id == "stub-beta"
    assert stt_a.text == "发送周报邮件"


async def test_http_engines_mock_transport_forward_rules_and_limits() -> None:
    """使用 httpx.MockTransport 验证 LC3 原始字节透传、SBC 转 PCM16 转发及 8 MiB 流超限拦截。"""
    captured_stt: list[tuple[str, bytes]] = []
    captured_tts: list[dict[str, object]] = []
    oversized_mode = False

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/stt/transcribe":
            ctype = request.headers.get("content-type", "")
            captured_stt.append((ctype, request.content))
            return httpx.Response(
                200,
                json={
                    "text": "远端转写成功",
                    "engine": "remote-stub-v1",
                    "sample_rate": int(request.url.params.get("sample_rate", "16000")),
                    "confidence": 0.99,
                },
            )
        if request.url.path == "/tts/synthesize":
            body = json.loads(request.content.decode("utf-8"))
            captured_tts.append(body)
            if oversized_mode:
                return httpx.Response(
                    200,
                    content=b"\x01" * (MAX_TTS_STREAM_BYTES + 128),
                    headers={"Content-Type": "audio/wav"},
                )
            return httpx.Response(
                200,
                content=_sample_wav(),
                headers={
                    "Content-Type": "audio/wav",
                    "X-TTS-Engine": "remote-stub-v1",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        pipeline = MediaPipeline.from_hub_config(
            HubConfig(extra_sections={"media": {"engine": "activated-alpha"}}),
            env={"BOTBOD_MEDIA_STUB_URL": "http://127.0.0.1:18080"},
            http_client=client,
        )

        # 1. LC3 保留原始字节以 application/octet-stream 发送，且透传路径不触发无效重型解码
        lc3_payload = b"\x23" * 60
        original_decode = pipeline.codecs.get("lc3").decode
        decode_called = False

        def _spy_decode(*args: object, **kwargs: object) -> object:
            nonlocal decode_called
            decode_called = True
            return original_decode(*args, **kwargs)  # type: ignore[arg-type]

        pipeline.codecs.get("lc3").decode = _spy_decode  # type: ignore[method-assign]
        try:
            res_lc3 = await pipeline.transcribe(lc3_payload, mime_type="audio/lc3")
        finally:
            pipeline.codecs.get("lc3").decode = original_decode  # type: ignore[method-assign]
        assert decode_called is False
        assert res_lc3.text == "远端转写成功"
        assert res_lc3.engine_id == "activated-alpha"
        assert captured_stt[-1] == ("application/octet-stream", lc3_payload)

        # 2. SBC 在本地完成校验与抽象解码后以 audio/pcm 转交远端
        sbc_payload = b"\x9c\x31\x20\xaa" + (b"\x55" * 60)
        res_sbc = await pipeline.transcribe(sbc_payload, mime_type="audio/sbc")
        assert res_sbc.text == "远端转写成功"
        assert captured_stt[-1][0] == "audio/pcm"
        assert len(captured_stt[-1][1]) > 0

        # 3. TTS 前置剥离控制符再转发，且响应引擎标识反映激活配置
        tts_res = await pipeline.synthesize("安全\x00过滤\x1b完毕", output_format="wav")
        assert captured_tts[-1]["text"] == "安全过滤完毕"
        assert tts_res.engine_id == "activated-alpha"

        # 4. 远端响应流超过 8 MiB 必须立即拦截抛出 PAYLOAD_TOO_LARGE
        oversized_mode = True
        with pytest.raises(MediaPipelineError) as stream_exc:
            await pipeline.synthesize("超限流测试", output_format="wav")
        assert stream_exc.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE


async def test_http_engines_timeout_and_connect_error_mapping() -> None:
    """验证远端超时映射 504 MEDIA_ENGINE_TIMEOUT 与不可达映射 503 MEDIA_ENGINE_UNAVAILABLE。"""

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    def _connect_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("simulated refused", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_timeout_handler),
        trust_env=False,
    ) as timeout_client:
        p_timeout = MediaPipeline.from_hub_config(
            None,
            env={"BOTBOD_MEDIA_STUB_URL": "http://127.0.0.1:18080"},
            http_client=timeout_client,
        )
        with pytest.raises(MediaPipelineError) as exc_stt_to:
            await p_timeout.transcribe(_sample_wav(), mime_type="audio/wav")
        assert exc_stt_to.value.code == MediaErrorCode.MEDIA_ENGINE_TIMEOUT
        assert exc_stt_to.value.http_status == 504
        assert exc_stt_to.value.retryable is True

        with pytest.raises(MediaPipelineError) as exc_tts_to:
            await p_timeout.synthesize("超时测试", output_format="wav")
        assert exc_tts_to.value.code == MediaErrorCode.MEDIA_ENGINE_TIMEOUT

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_connect_err_handler),
        trust_env=False,
    ) as down_client:
        p_down = MediaPipeline.from_hub_config(
            None,
            env={"BOTBOD_MEDIA_STUB_URL": "http://127.0.0.1:18080"},
            http_client=down_client,
        )
        with pytest.raises(MediaPipelineError) as exc_stt_down:
            await p_down.transcribe(_sample_wav(), mime_type="audio/wav")
        assert exc_stt_down.value.code == MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE
        assert exc_stt_down.value.http_status == 503
        assert exc_stt_down.value.retryable is True
