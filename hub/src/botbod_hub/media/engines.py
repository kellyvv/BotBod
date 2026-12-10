"""可插拔异步 STT / TTS 引擎协议、确定性本地桩、HTTP 异步桥接与引擎注册表。"""

from __future__ import annotations

import hashlib
import json
import math
import struct
from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol, runtime_checkable

import httpx

from botbod_hub.media.codecs import CodecRegistry
from botbod_hub.media.codecs.mp3 import generate_mpeg_frames
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.errors import (
    DEFAULT_STREAM_CHUNK_BYTES,
    MAX_TTS_STREAM_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import (
    AudioFormat,
    AudioInfo,
    PcmAudio,
    SynthesizedAudio,
    TranscriptResult,
    TtsTextValidation,
)
from botbod_hub.media.resample import (
    compute_rms_pcm16le,
    detect_dominant_freq_pcm16le,
    remix_channels_pcm16le,
    resample_pcm16le,
    run_offloaded,
)

# 与测试基线对齐的确定性主频 -> 文本短语映射表
DEFAULT_FREQ_PHRASE_MAP: tuple[tuple[float, str], ...] = (
    (440.0, "发送周报邮件"),
    (523.0, "查询今日待办"),
    (659.0, "归档报销发票"),
    (784.0, "读取环境传感器"),
)

_FORMAT_TO_MIME: dict[str, tuple[str, str]] = {
    "wav": ("wav", "audio/wav"),
    "wave": ("wav", "audio/wav"),
    "mp3": ("mp3", "audio/mpeg"),
    "mpeg": ("mp3", "audio/mpeg"),
    "pcm": ("pcm16le", "audio/pcm"),
    "pcm16": ("pcm16le", "audio/pcm"),
    "pcm16le": ("pcm16le", "audio/pcm"),
    "opus": ("opus", "audio/opus"),
    "lc3": ("lc3", "audio/lc3"),
    "sbc": ("sbc", "audio/sbc"),
}


def normalize_output_format(fmt: str) -> tuple[str, str]:
    """规范化 TTS 输出格式并返回 (codec_id, mime_type)，未知格式抛出 415。"""
    key = fmt.strip().lower()
    resolved = _FORMAT_TO_MIME.get(key)
    if resolved is None:
        raise MediaPipelineError(
            MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"不支持的 TTS 输出音频格式: {fmt!r}",
        )
    return resolved


def validate_sample_rate_hz(sample_rate_hz: object) -> int:
    """严格校验采样率必须为非布尔整数且落在 8000..192000 Hz 合法区间。"""
    if isinstance(sample_rate_hz, bool) or not isinstance(sample_rate_hz, int):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"sample_rate 必须为整数且不能为布尔值: {sample_rate_hz!r}",
        )
    if not (8000 <= sample_rate_hz <= 192000):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"sample_rate 超出有效范围 [8000, 192000]: {sample_rate_hz}",
        )
    return sample_rate_hz


@runtime_checkable
class SttEngine(Protocol):
    """可插拔异步语音转文本引擎协议。"""

    engine_id: str

    async def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        pcm: PcmAudio,
        audio_info: AudioInfo,
        language: str | None = None,
    ) -> TranscriptResult:
        """执行异步语音转文本。"""
        ...


@runtime_checkable
class TtsEngine(Protocol):
    """可插拔异步文本转语音引擎协议。"""

    engine_id: str

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        """执行异步文本转语音合成。"""
        ...


class DeterministicStubSttEngine:
    """纯标准库确定性本地 STT 引擎（支持 SHA-256 规则映射与主频识别）。"""

    def __init__(
        self,
        *,
        engine_id: str = "deterministic-local",
        phrases_by_sha256: Mapping[str, str] | None = None,
    ) -> None:
        self.engine_id = engine_id
        self._phrases_by_sha256: dict[str, str] = (
            dict(phrases_by_sha256) if phrases_by_sha256 else {}
        )

    def register_phrase(self, audio_bytes: bytes, text: str) -> str:
        """为指定音频字节注册确定性识别文本规则。"""
        digest = hashlib.sha256(audio_bytes).hexdigest()
        self._phrases_by_sha256[digest] = text
        return digest

    def _transcribe_sync(
        self,
        *,
        audio_bytes: bytes,
        pcm: PcmAudio,
        audio_info: AudioInfo,
        language: str | None,
    ) -> TranscriptResult:
        if audio_info.sha256 in self._phrases_by_sha256:
            text = self._phrases_by_sha256[audio_info.sha256]
            return TranscriptResult(
                text=text,
                engine_id=self.engine_id,
                codec=audio_info.codec,
                sample_rate_hz=audio_info.sample_rate_hz,
                channels=audio_info.channels,
                byte_length=audio_info.byte_length,
                audio_sha256=audio_info.sha256,
                duration_ms=audio_info.duration_ms,
                confidence=0.99 if text else 0.0,
                language=language,
                metadata={"matched_by": "sha256_raw"},
            )

        pcm_sha = pcm.sha256
        if pcm_sha in self._phrases_by_sha256:
            text = self._phrases_by_sha256[pcm_sha]
            return TranscriptResult(
                text=text,
                engine_id=self.engine_id,
                codec=audio_info.codec,
                sample_rate_hz=audio_info.sample_rate_hz,
                channels=audio_info.channels,
                byte_length=audio_info.byte_length,
                audio_sha256=audio_info.sha256,
                duration_ms=audio_info.duration_ms,
                confidence=0.99 if text else 0.0,
                language=language,
                metadata={"matched_by": "sha256_pcm"},
            )

        if audio_info.codec in ("pcm16le", "wav"):
            rms = compute_rms_pcm16le(pcm.pcm_bytes, channels=pcm.channels)
            if rms < 1e-6 or not any(pcm.pcm_bytes):
                return TranscriptResult(
                    text="",
                    engine_id=self.engine_id,
                    codec=audio_info.codec,
                    sample_rate_hz=audio_info.sample_rate_hz,
                    channels=audio_info.channels,
                    byte_length=audio_info.byte_length,
                    audio_sha256=audio_info.sha256,
                    duration_ms=audio_info.duration_ms,
                    confidence=0.0,
                    language=language,
                    metadata={"silence": True},
                )

            freq = detect_dominant_freq_pcm16le(
                pcm.pcm_bytes,
                sample_rate_hz=pcm.sample_rate_hz,
                channels=pcm.channels,
            )
            if freq <= 0.0:
                text = ""
                conf = 0.0
            else:
                best_freq, best_text = min(
                    DEFAULT_FREQ_PHRASE_MAP,
                    key=lambda item: abs(item[0] - freq),
                )
                if abs(best_freq - freq) <= 40.0:
                    text = best_text
                else:
                    text = f"[{self.engine_id}] 确定性语音转写({int(round(freq))}Hz)"
                conf = 0.99
        else:
            text = f"[{self.engine_id}:{audio_info.codec}] 语音指令({audio_info.sha256[:8]})"
            conf = 0.96

        return TranscriptResult(
            text=text,
            engine_id=self.engine_id,
            codec=audio_info.codec,
            sample_rate_hz=audio_info.sample_rate_hz,
            channels=audio_info.channels,
            byte_length=audio_info.byte_length,
            audio_sha256=audio_info.sha256,
            duration_ms=audio_info.duration_ms,
            confidence=conf,
            language=language,
            metadata={"bytes_len": len(audio_bytes)},
        )

    async def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        pcm: PcmAudio,
        audio_info: AudioInfo,
        language: str | None = None,
    ) -> TranscriptResult:
        _ = mime_type
        return await run_offloaded(
            self._transcribe_sync,
            audio_bytes=audio_bytes,
            pcm=pcm,
            audio_info=audio_info,
            language=language,
            payload_size=len(pcm.pcm_bytes),
        )


class DeterministicStubTtsEngine:
    """纯标准库确定性本地 TTS 引擎（随引擎标识与音色生成稳定字节指纹）。"""

    def __init__(
        self,
        *,
        engine_id: str = "deterministic-local",
        default_voice_id: str = "alloy",
        codecs: CodecRegistry | None = None,
    ) -> None:
        self.engine_id = engine_id
        self.default_voice_id = default_voice_id
        self._codecs = codecs or CodecRegistry()

    def _synthesize_sync(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str,
        sample_rate_hz: int,
        voice_id: str | None,
    ) -> SynthesizedAudio:
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, mime_type = normalize_output_format(output_format)
        resolved_voice = (voice_id or "").strip() or self.default_voice_id
        fp_material = f"{self.engine_id}|{resolved_voice}|{validation.cleaned_text}".encode()
        digest = hashlib.sha256(fp_material).digest()

        # 基于引擎与文本指纹计算确定性基频与时长，切换引擎即改变输出波形字节
        freq_hz = 260.0 + (int.from_bytes(digest[:2], "big") % 500)
        duration_ms = max(80, min(800, 80 + len(validation.cleaned_text) * 16))
        sample_count = max(1, (sample_rate_hz * duration_ms) // 1000)
        samples = [
            int(7000 * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate_hz))
            for idx in range(sample_count)
        ]
        pcm_bytes = struct.pack(f"<{sample_count}h", *samples)

        if codec_id == "pcm16le":
            audio_bytes = pcm_bytes
        elif codec_id == "wav":
            audio_bytes = pack_pcm16_to_wav(pcm_bytes, sample_rate_hz=sample_rate_hz, channels=1)
        elif codec_id == "mp3":
            audio_bytes = generate_mpeg_frames(
                sample_rate_hz=sample_rate_hz,
                channels=1,
                duration_ms=duration_ms,
                fingerprint=fp_material,
            )
        else:
            pcm_model = PcmAudio(
                pcm_bytes=pcm_bytes,
                sample_rate_hz=sample_rate_hz,
                channels=1,
                sample_width_bytes=2,
                source_codec="pcm16le",
            )
            plugin = self._codecs.get(codec_id)
            audio_bytes = plugin.encode(
                pcm_model,
                format_hint=AudioFormat(
                    codec=codec_id,
                    sample_rate_hz=sample_rate_hz,
                    channels=1,
                ),
            )

        if len(audio_bytes) > MAX_TTS_STREAM_BYTES:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"合成音频超过 {MAX_TTS_STREAM_BYTES} 字节流上限",
            )

        return SynthesizedAudio(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=resolved_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=duration_ms,
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        return await run_offloaded(
            self._synthesize_sync,
            validation=validation,
            output_format=output_format,
            sample_rate_hz=sample_rate_hz,
            voice_id=voice_id,
            payload_size=max(validation.utf8_bytes * 64, 4097),
        )


def _map_http_error_response(resp: httpx.Response, *, fallback_msg: str) -> MediaPipelineError:
    error_code_str: str | None = None
    msg = fallback_msg
    try:
        data = resp.json()
        if isinstance(data, dict):
            raw_err = data.get("error")
            if isinstance(raw_err, str):
                error_code_str = raw_err.strip()
            raw_msg = data.get("message")
            if isinstance(raw_msg, str) and raw_msg.strip():
                msg = raw_msg.strip()
    except Exception:  # noqa: BLE001
        pass

    if error_code_str:
        try:
            code = MediaErrorCode(error_code_str)
            return MediaPipelineError(code, msg, http_status=resp.status_code)
        except ValueError:
            pass

    if resp.status_code == 413:
        return MediaPipelineError(MediaErrorCode.PAYLOAD_TOO_LARGE, msg, http_status=413)
    if resp.status_code == 415:
        return MediaPipelineError(MediaErrorCode.UNSUPPORTED_MEDIA_TYPE, msg, http_status=415)
    if resp.status_code in (400, 422):
        return MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD, msg, http_status=resp.status_code
        )
    return MediaPipelineError(
        MediaErrorCode.MEDIA_BACKEND_ERROR,
        f"{fallback_msg} (HTTP {resp.status_code})",
        http_status=502,
    )


class HttpSttEngine:
    """异步 HTTP STT 桥接引擎（使用 trust_env=False 防止代理干扰本地回环）。"""

    def __init__(
        self,
        url: str,
        *,
        engine_id: str = "http-stt",
        reported_engine_id: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 15.0,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.url = url.strip()
        self.engine_id = engine_id
        self._reported_engine_id = reported_engine_id
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)
        self._extra_headers = dict(headers) if headers else {}

    async def aclose(self) -> None:
        """关闭内部持有的 HTTP 客户端连接池。"""
        if self._owns_client:
            await self._client.aclose()

    async def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        pcm: PcmAudio,
        audio_info: AudioInfo,
        language: str | None = None,
    ) -> TranscriptResult:
        # 兼容转发策略：wav/pcm16le/opus 透传；lc3 保持原字节以 octet-stream 发送保留 SHA-256；
        # sbc 经本地抽象解码为 PCM16LE 以 audio/pcm 转交远端，防止远端不识 audio/sbc 报 415
        if audio_info.codec == "sbc":
            forward_bytes = pcm.pcm_bytes
            forward_mime = "audio/pcm"
            forward_sr = pcm.sample_rate_hz
        elif audio_info.codec == "lc3":
            forward_bytes = audio_bytes
            forward_mime = "application/octet-stream"
            forward_sr = audio_info.sample_rate_hz
        elif audio_info.codec == "opus":
            forward_bytes = audio_bytes
            forward_mime = "audio/opus"
            forward_sr = audio_info.sample_rate_hz
        elif audio_info.codec == "wav":
            forward_bytes = audio_bytes
            forward_mime = "audio/wav"
            forward_sr = audio_info.sample_rate_hz
        elif audio_info.codec == "mp3":
            forward_bytes = audio_bytes
            forward_mime = "audio/mpeg"
            forward_sr = audio_info.sample_rate_hz
        else:
            forward_bytes = audio_bytes
            forward_mime = mime_type if mime_type and mime_type != "audio/pcm16le" else "audio/pcm"
            forward_sr = audio_info.sample_rate_hz

        req_headers = dict(self._extra_headers)
        req_headers["Content-Type"] = forward_mime
        params: dict[str, str] = {"sample_rate": str(forward_sr)}
        if language:
            params["language"] = language

        try:
            resp = await self._client.post(
                self.url,
                content=forward_bytes,
                headers=req_headers,
                params=params,
            )
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"远端 STT 服务请求超时: {exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"远端 STT 服务不可达: {exc}",
            ) from exc

        if resp.status_code >= 400:
            raise _map_http_error_response(resp, fallback_msg="远端 STT 返回错误")

        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"远端 STT 响应非合法 JSON: {exc}",
            ) from exc

        if not isinstance(data, dict) or "text" not in data:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "远端 STT 响应缺少 text 字段",
            )

        active_engine = self._reported_engine_id or str(data.get("engine") or self.engine_id)
        return TranscriptResult(
            text=str(data.get("text", "")),
            engine_id=active_engine,
            codec=audio_info.codec,
            sample_rate_hz=int(data.get("sample_rate", audio_info.sample_rate_hz)),
            channels=audio_info.channels,
            byte_length=audio_info.byte_length,
            audio_sha256=audio_info.sha256,
            duration_ms=audio_info.duration_ms,
            confidence=float(data.get("confidence", 0.99)),
            language=language,
            metadata={"remote_engine": data.get("engine")},
        )


_FRAME_ENCODED_FORMATS: frozenset[str] = frozenset({"opus", "lc3", "sbc"})


class HttpTtsEngine:
    """异步 HTTP TTS 桥接引擎（流式读取、8 MiB 防护与帧格式本地协商转换）。"""

    def __init__(
        self,
        url: str,
        *,
        engine_id: str = "http-tts",
        reported_engine_id: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
        headers: Mapping[str, str] | None = None,
        codecs: CodecRegistry | None = None,
    ) -> None:
        self.url = url.strip()
        self.engine_id = engine_id
        self._reported_engine_id = reported_engine_id
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)
        self._extra_headers = dict(headers) if headers else {}
        self._codecs = codecs

    async def aclose(self) -> None:
        """关闭内部持有的 HTTP 客户端连接池。"""
        if self._owns_client:
            await self._client.aclose()

    def _transcode_remote_audio_sync(
        self,
        audio_bytes: bytes,
        *,
        mime_type: str | None,
        target_codec_id: str,
        target_sample_rate_hz: int,
    ) -> bytes:
        codec_reg = self._codecs or CodecRegistry()
        target_plugin = codec_reg.get(target_codec_id)
        src_plugin = codec_reg.resolve(mime_type=mime_type, data=audio_bytes)
        src_plugin.validate(audio_bytes)
        pcm = src_plugin.decode(audio_bytes)
        raw_pcm = pcm.pcm_bytes
        cur_ch = pcm.channels
        cur_sr = pcm.sample_rate_hz
        if cur_ch != 1:
            raw_pcm = remix_channels_pcm16le(raw_pcm, cur_ch, 1)
            cur_ch = 1
        if cur_sr != target_sample_rate_hz:
            raw_pcm = resample_pcm16le(raw_pcm, cur_sr, target_sample_rate_hz, cur_ch)
            cur_sr = target_sample_rate_hz
        norm_pcm = PcmAudio(
            pcm_bytes=raw_pcm,
            sample_rate_hz=cur_sr,
            channels=cur_ch,
            sample_width_bytes=2,
            source_codec=pcm.source_codec,
            metadata=pcm.metadata,
        )
        encoded = target_plugin.encode(
            norm_pcm,
            format_hint=AudioFormat(
                codec=target_codec_id,
                sample_rate_hz=target_sample_rate_hz,
                channels=1,
            ),
        )
        if not encoded:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"本地编码器转换 {target_codec_id} 返回空字节",
            )
        if len(encoded) > MAX_TTS_STREAM_BYTES:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"转换后 TTS 音频超过 {MAX_TTS_STREAM_BYTES} 字节上限",
            )
        return encoded

    async def stream_synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> AsyncIterator[bytes]:
        """边接收远端 TTS 响应流边严格校验 8 MiB 上限；帧编码格式经本地转换输出。"""
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        if codec_id in _FRAME_ENCODED_FORMATS:
            synthesized = await self.synthesize(
                validation=validation,
                output_format=output_format,
                sample_rate_hz=sample_rate_hz,
                voice_id=voice_id,
            )
            data = synthesized.audio_bytes
            for idx in range(0, len(data), DEFAULT_STREAM_CHUNK_BYTES):
                yield data[idx : idx + DEFAULT_STREAM_CHUNK_BYTES]
            return

        remote_fmt = "pcm16" if codec_id == "pcm16le" else codec_id
        payload: dict[str, Any] = {
            "text": validation.cleaned_text,
            "format": remote_fmt,
            "sample_rate": sample_rate_hz,
        }
        if voice_id:
            payload["voice_id"] = voice_id

        total_bytes = 0
        try:
            async with self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=self._extra_headers,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise _map_http_error_response(resp, fallback_msg="远端 TTS 返回错误")
                async for chunk in resp.aiter_bytes(chunk_size=DEFAULT_STREAM_CHUNK_BYTES):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_TTS_STREAM_BYTES:
                        raise MediaPipelineError(
                            MediaErrorCode.PAYLOAD_TOO_LARGE,
                            f"远端 TTS 音频流超过 {MAX_TTS_STREAM_BYTES} 字节上限",
                        )
                    yield chunk
        except MediaPipelineError:
            raise
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"远端 TTS 服务请求超时: {exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"远端 TTS 服务不可达: {exc}",
            ) from exc

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, default_mime = normalize_output_format(output_format)
        needs_local_encode = codec_id in _FRAME_ENCODED_FORMATS
        if needs_local_encode:
            remote_fmt = "wav"
            resp_mime = "audio/wav"
        else:
            remote_fmt = "pcm16" if codec_id == "pcm16le" else codec_id
            resp_mime = default_mime
        payload: dict[str, Any] = {
            "text": validation.cleaned_text,
            "format": remote_fmt,
            "sample_rate": sample_rate_hz,
        }
        if voice_id:
            payload["voice_id"] = voice_id

        chunks: list[bytes] = []
        total_bytes = 0
        remote_engine_hdr: str | None = None

        try:
            async with self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=self._extra_headers,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise _map_http_error_response(resp, fallback_msg="远端 TTS 返回错误")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype:
                    resp_mime = ctype
                remote_engine_hdr = resp.headers.get("x-tts-engine")
                async for chunk in resp.aiter_bytes(chunk_size=DEFAULT_STREAM_CHUNK_BYTES):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_TTS_STREAM_BYTES:
                        raise MediaPipelineError(
                            MediaErrorCode.PAYLOAD_TOO_LARGE,
                            f"远端 TTS 音频流超过 {MAX_TTS_STREAM_BYTES} 字节上限",
                        )
                    chunks.append(chunk)
        except MediaPipelineError:
            raise
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"远端 TTS 服务请求超时: {exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"远端 TTS 服务不可达: {exc}",
            ) from exc

        audio_bytes = b"".join(chunks)
        if not audio_bytes:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "远端 TTS 返回空音频流",
            )

        out_mime = resp_mime
        if needs_local_encode:
            audio_bytes = await run_offloaded(
                self._transcode_remote_audio_sync,
                audio_bytes,
                mime_type=resp_mime,
                target_codec_id=codec_id,
                target_sample_rate_hz=sample_rate_hz,
                payload_size=len(audio_bytes),
            )
            out_mime = default_mime

        active_engine = self._reported_engine_id or remote_engine_hdr or self.engine_id
        return SynthesizedAudio(
            audio_bytes=audio_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=active_engine,
            voice_id=voice_id,
            sample_rate_hz=sample_rate_hz,
            duration_ms=max(100, len(validation.cleaned_text) * 16),
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


class EngineRegistry:
    """STT 与 TTS 引擎插件注册中心，支持多引擎注册与激活热切换。"""

    def __init__(
        self,
        *,
        default_stt_id: str = "deterministic-local",
        default_tts_id: str = "deterministic-local",
    ) -> None:
        self._stt_engines: dict[str, SttEngine] = {}
        self._tts_engines: dict[str, TtsEngine] = {}
        self._active_stt_id = default_stt_id
        self._active_tts_id = default_tts_id

    @classmethod
    def from_media_config(
        cls,
        config: MediaConfig,
        *,
        codecs: CodecRegistry | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> EngineRegistry:
        """根据 MediaConfig 构建并激活对应 STT/TTS 引擎实例。"""
        reg = cls(default_stt_id=config.stt_engine, default_tts_id=config.tts_engine)
        codec_reg = codecs or CodecRegistry(
            strict_sbc_crc=config.strict_sbc_crc,
            strict_opus_dtx=config.strict_opus_dtx,
        )

        # 仅在本地桩处于启用状态时注册确定性本地桩引擎；若显式禁用且无远端 URL，保持未注册以返回 503
        if config.stub_enabled:
            local_stt = DeterministicStubSttEngine(engine_id=config.stt_engine)
            local_tts = DeterministicStubTtsEngine(
                engine_id=config.tts_engine,
                default_voice_id=config.default_voice_id,
                codecs=codec_reg,
            )
            reg.register_stt(local_stt, activate=True)
            reg.register_tts(local_tts, activate=True)

        reported_stt = config.stt_engine if config.explicit_engine_configured else None
        reported_tts = config.tts_engine if config.explicit_engine_configured else None

        if config.stt_url:
            http_stt = HttpSttEngine(
                config.stt_url,
                engine_id=config.stt_engine,
                reported_engine_id=reported_stt,
                client=http_client,
                timeout_s=config.request_timeout_s,
            )
            reg.register_stt(http_stt, activate=True)

        if config.tts_url:
            http_tts = HttpTtsEngine(
                config.tts_url,
                engine_id=config.tts_engine,
                reported_engine_id=reported_tts,
                client=http_client,
                timeout_s=config.request_timeout_s,
                codecs=codec_reg,
            )
            reg.register_tts(http_tts, activate=True)

        # 延迟导入并按需装配跨平台开源与 2026 主流云端真实 STT / TTS 引擎（核心依赖零膨胀）
        from botbod_hub.media.cloud_providers import (
            DEFAULT_DASHSCOPE_STT_MODEL,
            DEFAULT_DASHSCOPE_TTS_MODEL,
            DEFAULT_DASHSCOPE_TTS_VOICE,
            DEFAULT_GEMINI_STT_MODEL,
            DEFAULT_GEMINI_TTS_MODEL,
            DEFAULT_GEMINI_TTS_VOICE,
            DEFAULT_OPENAI_API_BASE,
            DEFAULT_OPENAI_STT_MODEL,
            DEFAULT_OPENAI_TTS_MODEL,
            DEFAULT_OPENAI_TTS_VOICE,
            DEFAULT_XAI_STT_MODEL,
            DEFAULT_XAI_TTS_VOICE,
            DashScopeSttEngine,
            DashScopeTtsEngine,
            GeminiSttEngine,
            GeminiTtsEngine,
            XaiSttEngine,
            XaiTtsEngine,
        )
        from botbod_hub.media.providers import (
            EdgeTtsEngine,
            FasterWhisperSttEngine,
            OpenAiCompatibleSttEngine,
            OpenAiCompatibleTtsEngine,
            SystemLocalTtsEngine,
        )

        stt_key = config.stt_engine.strip().lower()
        if not config.stt_url:
            if stt_key == "faster-whisper":
                reg.register_stt(
                    FasterWhisperSttEngine(
                        model_size=config.whisper_model,
                        device=config.whisper_device,
                        compute_type=config.whisper_compute_type,
                        default_language=config.stt_language or "zh",
                        engine_id=config.stt_engine,
                    ),
                    activate=True,
                )
            elif stt_key == "gemini":
                eff_model = (
                    DEFAULT_GEMINI_STT_MODEL
                    if config.stt_model in {"", "whisper-1"}
                    else config.stt_model
                )
                reg.register_stt(
                    GeminiSttEngine(
                        api_key=config.stt_api_key,
                        api_base=config.stt_api_base,
                        model=eff_model,
                        default_language=config.stt_language,
                        engine_id=config.stt_engine,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif stt_key in {"aliyun-bailian", "dashscope", "qwen"}:
                eff_model = (
                    DEFAULT_DASHSCOPE_STT_MODEL
                    if config.stt_model in {"", "whisper-1"}
                    else config.stt_model
                )
                reg.register_stt(
                    DashScopeSttEngine(
                        api_key=config.stt_api_key,
                        api_base=config.stt_api_base,
                        model=eff_model,
                        default_language=config.stt_language,
                        engine_id=config.stt_engine,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif stt_key in {"xai", "grok-voice"}:
                eff_model = (
                    DEFAULT_XAI_STT_MODEL
                    if config.stt_model in {"", "whisper-1"}
                    else config.stt_model
                )
                reg.register_stt(
                    XaiSttEngine(
                        api_key=config.stt_api_key,
                        api_base=config.stt_api_base,
                        model=eff_model,
                        default_language=config.stt_language,
                        engine_id=config.stt_engine,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif stt_key == "openai":
                eff_model = (
                    DEFAULT_OPENAI_STT_MODEL
                    if config.stt_model in {"", "whisper-1"}
                    else config.stt_model
                )
                reg.register_stt(
                    OpenAiCompatibleSttEngine(
                        api_base=config.stt_api_base or DEFAULT_OPENAI_API_BASE,
                        api_key=config.stt_api_key,
                        model=eff_model,
                        default_language=config.stt_language,
                        engine_id=config.stt_engine,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif stt_key in {"openai-compatible", "openai-stt"} and config.stt_api_base:
                reg.register_stt(
                    OpenAiCompatibleSttEngine(
                        api_base=config.stt_api_base,
                        api_key=config.stt_api_key,
                        model=config.stt_model,
                        default_language=config.stt_language,
                        engine_id=config.stt_engine,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif (
                stt_key == "deterministic-local"
                and config.explicit_stt_configured
                and config.stt_engine not in reg._stt_engines
            ):
                reg.register_stt(
                    DeterministicStubSttEngine(engine_id=config.stt_engine),
                    activate=True,
                )

        tts_key = config.tts_engine.strip().lower()
        if not config.tts_url:
            if tts_key == "edge-tts":
                reg.register_tts(
                    EdgeTtsEngine(
                        default_voice_id=config.tts_voice or "zh-CN-XiaoxiaoNeural",
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key in {"system-local", "local-tts", "piper", "macos-say"}:
                reg.register_tts(
                    SystemLocalTtsEngine(
                        default_voice_id=config.tts_voice,
                        piper_model_path=config.piper_model_path,
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key == "gemini":
                eff_tts_model = (
                    DEFAULT_GEMINI_TTS_MODEL
                    if config.tts_model in {"", "tts-1"}
                    else config.tts_model
                )
                reg.register_tts(
                    GeminiTtsEngine(
                        api_key=config.tts_api_key,
                        api_base=config.tts_api_base,
                        model=eff_tts_model,
                        default_voice_id=config.tts_voice or DEFAULT_GEMINI_TTS_VOICE,
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key in {"aliyun-bailian", "dashscope", "qwen"}:
                eff_tts_model = (
                    DEFAULT_DASHSCOPE_TTS_MODEL
                    if config.tts_model in {"", "tts-1"}
                    else config.tts_model
                )
                reg.register_tts(
                    DashScopeTtsEngine(
                        api_key=config.tts_api_key,
                        api_base=config.tts_api_base,
                        model=eff_tts_model,
                        default_voice_id=config.tts_voice or DEFAULT_DASHSCOPE_TTS_VOICE,
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key in {"xai", "grok-voice"}:
                reg.register_tts(
                    XaiTtsEngine(
                        api_key=config.tts_api_key,
                        api_base=config.tts_api_base,
                        default_voice_id=config.tts_voice or DEFAULT_XAI_TTS_VOICE,
                        default_language=config.stt_language or "zh",
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key == "openai":
                eff_tts_model = (
                    DEFAULT_OPENAI_TTS_MODEL
                    if config.tts_model in {"", "tts-1"}
                    else config.tts_model
                )
                reg.register_tts(
                    OpenAiCompatibleTtsEngine(
                        api_base=config.tts_api_base or DEFAULT_OPENAI_API_BASE,
                        api_key=config.tts_api_key,
                        model=eff_tts_model,
                        default_voice_id=config.tts_voice or DEFAULT_OPENAI_TTS_VOICE,
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif tts_key in {"openai-compatible", "openai-tts"} and config.tts_api_base:
                reg.register_tts(
                    OpenAiCompatibleTtsEngine(
                        api_base=config.tts_api_base,
                        api_key=config.tts_api_key,
                        model=config.tts_model,
                        default_voice_id=config.tts_voice or config.default_voice_id,
                        engine_id=config.tts_engine,
                        codecs=codec_reg,
                        client=http_client,
                        timeout_s=max(config.request_timeout_s, 30.0),
                    ),
                    activate=True,
                )
            elif (
                tts_key == "deterministic-local"
                and config.explicit_tts_configured
                and config.tts_engine not in reg._tts_engines
            ):
                reg.register_tts(
                    DeterministicStubTtsEngine(
                        engine_id=config.tts_engine,
                        default_voice_id=config.default_voice_id,
                        codecs=codec_reg,
                    ),
                    activate=True,
                )

        return reg

    def register_stt(self, engine: SttEngine, *, activate: bool = False) -> None:
        self._stt_engines[engine.engine_id] = engine
        if activate or self._active_stt_id not in self._stt_engines:
            self._active_stt_id = engine.engine_id

    def register_tts(self, engine: TtsEngine, *, activate: bool = False) -> None:
        self._tts_engines[engine.engine_id] = engine
        if activate or self._active_tts_id not in self._tts_engines:
            self._active_tts_id = engine.engine_id

    def set_active_stt(self, engine_id: str) -> None:
        if engine_id not in self._stt_engines:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"未注册的 STT 引擎标识: {engine_id!r}",
            )
        self._active_stt_id = engine_id

    def set_active_tts(self, engine_id: str) -> None:
        if engine_id not in self._tts_engines:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"未注册的 TTS 引擎标识: {engine_id!r}",
            )
        self._active_tts_id = engine_id

    @property
    def active_stt_id(self) -> str:
        return self._active_stt_id

    @property
    def active_tts_id(self) -> str:
        return self._active_tts_id

    def get_stt(self, engine_id: str | None = None) -> SttEngine:
        key = engine_id or self._active_stt_id
        engine = self._stt_engines.get(key)
        if engine is None:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"STT 引擎不可用: {key!r}",
            )
        return engine

    def get_tts(self, engine_id: str | None = None) -> TtsEngine:
        key = engine_id or self._active_tts_id
        engine = self._tts_engines.get(key)
        if engine is None:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"TTS 引擎不可用: {key!r}",
            )
        return engine

    def list_stt_engines(self) -> tuple[str, ...]:
        return tuple(sorted(self._stt_engines.keys()))

    def list_tts_engines(self) -> tuple[str, ...]:
        return tuple(sorted(self._tts_engines.keys()))

    async def aclose(self) -> None:
        """关闭所有已注册 HTTP 引擎的底层连接。"""
        seen: set[int] = set()
        for engine in list(self._stt_engines.values()) + list(self._tts_engines.values()):
            if id(engine) in seen:
                continue
            seen.add(id(engine))
            aclose_fn = getattr(engine, "aclose", None)
            if callable(aclose_fn):
                res = aclose_fn()
                if hasattr(res, "__await__"):
                    await res


def _json_dumps_safe(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)
