"""跨平台开源可插拔 STT / TTS 真实语音引擎集合（全延迟导入，核心包零膨胀）。"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

import httpx

from botbod_hub.media.codecs import CodecRegistry
from botbod_hub.media.codecs.wav import WavCodecPlugin, pack_pcm16_to_wav
from botbod_hub.media.engines import normalize_output_format, validate_sample_rate_hz
from botbod_hub.media.errors import MAX_TTS_STREAM_BYTES, MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import (
    AudioFormat,
    AudioInfo,
    PcmAudio,
    SynthesizedAudio,
    TranscriptResult,
    TtsTextValidation,
)
from botbod_hub.media.resample import remix_channels_pcm16le, resample_pcm16le, run_offloaded

_COMMON_FFMPEG_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/bin/ffmpeg",
    "/opt/homebrew/opt/ffmpeg@4/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)
_FRAME_ENCODED_FORMATS: frozenset[str] = frozenset({"opus", "lc3", "sbc"})


def find_ffmpeg_binary() -> str | None:
    """跨平台定位宿主机可用的 ffmpeg 可执行文件路径。"""
    env_bin = os.environ.get("BOTBOD_FFMPEG_PATH", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in _COMMON_FFMPEG_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


async def decode_audio_with_ffmpeg(
    audio_bytes: bytes,
    *,
    input_format: str | None = None,
    sample_rate_hz: int = 16000,
    channels: int = 1,
    timeout_s: float = 30.0,
) -> bytes:
    """使用宿主机 ffmpeg 将任意音频流解码并重采样为标准 PCM16LE 字节流。"""
    ffmpeg_bin = find_ffmpeg_binary()
    if not ffmpeg_bin:
        raise MediaPipelineError(
            MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
            "宿主机未检测到 ffmpeg，无法转码压缩音频流（请安装 ffmpeg 或设置 BOTBOD_FFMPEG_PATH）",
        )
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
    if input_format:
        cmd.extend(["-f", input_format])
    cmd.extend(
        [
            "-i",
            "pipe:0",
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate_hz),
            "-f",
            "s16le",
            "pipe:1",
        ]
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=audio_bytes),
            timeout=timeout_s,
        )
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise MediaPipelineError(
            MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
            "ffmpeg 音频转码超时",
        ) from exc

    if proc.returncode != 0 or not stdout:
        err_msg = stderr.decode("utf-8", errors="ignore").strip()[:240]
        raise MediaPipelineError(
            MediaErrorCode.MEDIA_BACKEND_ERROR,
            f"ffmpeg 音频转码失败: {err_msg or '输出为空'}",
        )
    if len(stdout) > MAX_TTS_STREAM_BYTES:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"转码后音频超出 {MAX_TTS_STREAM_BYTES} 字节上限",
        )
    return stdout


def _pcm_to_target_format(
    pcm_bytes: bytes,
    *,
    sample_rate_hz: int,
    target_codec_id: str,
    codecs: CodecRegistry | None = None,
) -> tuple[bytes, str]:
    """将单声道 PCM16LE 封装或编码为目标 TTS 输出格式。"""
    if target_codec_id == "pcm16le":
        return pcm_bytes, "audio/pcm"
    if target_codec_id == "wav":
        return pack_pcm16_to_wav(pcm_bytes, sample_rate_hz=sample_rate_hz, channels=1), "audio/wav"
    codec_reg = codecs or CodecRegistry()
    plugin = codec_reg.get(target_codec_id)
    pcm = PcmAudio(
        pcm_bytes=pcm_bytes,
        sample_rate_hz=sample_rate_hz,
        channels=1,
        sample_width_bytes=2,
        source_codec="pcm16le",
    )
    encoded = plugin.encode(
        pcm,
        format_hint=AudioFormat(codec=target_codec_id, sample_rate_hz=sample_rate_hz, channels=1),
    )
    _, mime = normalize_output_format(target_codec_id)
    return encoded, mime


def _estimate_pcm_duration_ms(pcm_bytes: bytes, sample_rate_hz: int, channels: int = 1) -> int:
    frame_bytes = max(1, 2 * channels)
    samples = len(pcm_bytes) // frame_bytes
    return max(100, int(round((samples * 1000.0) / float(max(1, sample_rate_hz)))))


def _resolve_openai_endpoint(base_url: str, suffix: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith(suffix):
        return clean
    return f"{clean}{suffix}"


class OpenAiCompatibleSttEngine:
    """兼容 OpenAI /v1/audio/transcriptions 协议的开源/云端通用 STT 引擎。

    一套实现即可对接本地自托管 whisper.cpp、faster-whisper-server、Speaches、
    LocalAI 以及 Groq、OpenAI 等任意兼容服务。
    """

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str | None = None,
        model: str = "whisper-1",
        default_language: str | None = None,
        engine_id: str = "openai-compatible",
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self.endpoint = _resolve_openai_endpoint(api_base, "/audio/transcriptions")
        self._api_key = (api_key or "").strip()
        self._model = model.strip() or "whisper-1"
        self._default_language = _normalize_stt_language(default_language)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)

    async def aclose(self) -> None:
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
        # 若入站为裸 PCM16LE 或解码后可用 PCM，统一封装为通用 WAV 确保全服务端兼容
        if audio_info.codec in ("pcm16le", "sbc") and pcm.pcm_bytes:
            upload_bytes = pack_pcm16_to_wav(
                pcm.pcm_bytes,
                sample_rate_hz=pcm.sample_rate_hz,
                channels=pcm.channels,
            )
            filename = "audio.wav"
            upload_mime = "audio/wav"
        else:
            upload_bytes = audio_bytes
            ext = "wav" if "wav" in mime_type else ("mp3" if "mpeg" in mime_type else "bin")
            filename = f"audio.{ext}"
            upload_mime = mime_type or "audio/wav"

        form_data: dict[str, str] = {"model": self._model}
        eff_lang = _normalize_stt_language(language) or self._default_language
        if eff_lang:
            form_data["language"] = eff_lang

        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        try:
            resp = await self._client.post(
                self.endpoint,
                data=form_data,
                files={"file": (filename, upload_bytes, upload_mime)},
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"兼容 STT 服务请求超时: {exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"兼容 STT 服务不可达: {exc}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"兼容 STT 服务返回状态码 {resp.status_code}: {resp.text[:200]}",
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"兼容 STT 响应非合法 JSON: {exc}",
            ) from exc

        text = str(data.get("text", "")).strip() if isinstance(data, dict) else ""
        return TranscriptResult(
            text=text,
            engine_id=self.engine_id,
            codec=audio_info.codec,
            sample_rate_hz=audio_info.sample_rate_hz,
            channels=audio_info.channels,
            byte_length=audio_info.byte_length,
            audio_sha256=audio_info.sha256,
            duration_ms=audio_info.duration_ms,
            confidence=0.98 if text else 0.0,
            language=eff_lang or None,
            metadata={"model": self._model},
        )


def _is_cjk_char(ch: str) -> bool:
    """判断字符是否属于中文汉字、日文假名或全角中文标点（用于无空格语言拼接）。"""
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0x3040 <= code <= 0x30FF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def _has_japanese_kana(text: str) -> bool:
    return any(0x3040 <= ord(ch) <= 0x30FF for ch in text)


def _has_han_char(text: str) -> bool:
    return any(0x3400 <= ord(ch) <= 0x4DBF or 0x4E00 <= ord(ch) <= 0x9FFF for ch in text)


def _join_transcript_segments(pieces: list[str]) -> str:
    """智能拼接多段语音转写文本：英文与拉丁词段之间自动补空格，中日文段与标点保持紧凑。"""
    cleaned = [p.strip() for p in pieces if p and p.strip()]
    if not cleaned:
        return ""
    out: list[str] = [cleaned[0]]
    for seg in cleaned[1:]:
        prev = out[-1]
        if prev and seg:
            prev_last = prev[-1]
            cur_first = seg[0]
            if _is_cjk_char(prev_last) and _is_cjk_char(cur_first):
                out.append(seg)
            elif cur_first in ",.!?;:)]}'\"，。！？；：、）】》」』":
                out.append(seg)
            elif prev_last in "([{（【《「『":
                out.append(seg)
            else:
                out.append(" " + seg)
        else:
            out.append(seg)
    return "".join(out).strip()


def _normalize_stt_language(raw: str | None) -> str | None:
    """归一化 STT 语言参数：空串或 auto 转为 None 以启用模型自动语种检测。"""
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() in {"auto", "detect", "multilingual"}:
        return None
    return cleaned


class FasterWhisperSttEngine:
    """基于 faster-whisper（CTranslate2）的跨平台离线开源本地语音识别引擎。"""

    def __init__(
        self,
        *,
        model_size: str = "small",
        device: str = "auto",
        compute_type: str = "int8",
        default_language: str | None = None,
        engine_id: str = "faster-whisper",
    ) -> None:
        self.engine_id = engine_id
        self._model_size = model_size.strip() or "small"
        self._device = device.strip() or "auto"
        self._compute_type = compute_type.strip() or "int8"
        self._default_language = _normalize_stt_language(default_language)
        self._model: Any = None
        self._load_lock = threading.Lock()

    def _ensure_model_sync(self) -> Any:
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                from faster_whisper import WhisperModel  # type: ignore[import-not-found]
            except ImportError as exc:
                raise MediaPipelineError(
                    MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                    "未安装 faster-whisper，请执行 pip install \"botbod-hub[voice]\" "
                    "或 pip install faster-whisper",
                ) from exc
            self._model = WhisperModel(
                self._model_size,
                device=self._device,
                compute_type=self._compute_type,
            )
            return self._model

    def _transcribe_sync(
        self,
        *,
        pcm: PcmAudio,
        audio_info: AudioInfo,
        language: str | None,
    ) -> TranscriptResult:
        model = self._ensure_model_sync()
        raw_pcm = pcm.pcm_bytes
        if pcm.channels != 1:
            raw_pcm = remix_channels_pcm16le(raw_pcm, pcm.channels, 1)
        if pcm.sample_rate_hz != 16000:
            raw_pcm = resample_pcm16le(raw_pcm, pcm.sample_rate_hz, 16000, 1)

        eff_lang = _normalize_stt_language(language) or self._default_language
        transcribe_kwargs: dict[str, Any] = {
            "language": eff_lang,
            "vad_filter": True,
            "beam_size": 5,
            "condition_on_previous_text": False,
            "no_speech_threshold": 0.6,
        }
        if eff_lang and eff_lang.lower().startswith("zh"):
            transcribe_kwargs["initial_prompt"] = "简体中文。"

        # 直接传入 16kHz float32 数组：免写临时文件，规避 PyAV 19 接口不兼容
        try:
            import numpy as np  # type: ignore[import-not-found]

            audio_input: Any = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
            segments, info = model.transcribe(audio_input, **transcribe_kwargs)
            pieces = [seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()]
            text = _join_transcript_segments(pieces)
            detected_lang = getattr(info, "language", eff_lang)
        except ImportError:
            wav_bytes = pack_pcm16_to_wav(raw_pcm, sample_rate_hz=16000, channels=1)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp_f:
                tmp_f.write(wav_bytes)
                tmp_f.flush()
                segments, info = model.transcribe(tmp_f.name, **transcribe_kwargs)
                pieces = [seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()]
                text = _join_transcript_segments(pieces)
                detected_lang = getattr(info, "language", eff_lang)

        return TranscriptResult(
            text=text,
            engine_id=self.engine_id,
            codec=audio_info.codec,
            sample_rate_hz=audio_info.sample_rate_hz,
            channels=audio_info.channels,
            byte_length=audio_info.byte_length,
            audio_sha256=audio_info.sha256,
            duration_ms=audio_info.duration_ms,
            confidence=0.95 if text else 0.0,
            language=str(detected_lang) if detected_lang else eff_lang,
            metadata={"model": self._model_size},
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
        _ = (audio_bytes, mime_type)
        return await run_offloaded(
            self._transcribe_sync,
            pcm=pcm,
            audio_info=audio_info,
            language=language,
            payload_size=max(len(pcm.pcm_bytes), 8192),
        )


class EdgeTtsEngine:
    """跨平台零费用神经网络语音合成引擎（基于 edge-tts，无 GPU 要求）。"""

    def __init__(
        self,
        *,
        default_voice_id: str = "zh-CN-XiaoxiaoNeural",
        engine_id: str = "edge-tts",
        codecs: CodecRegistry | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._default_voice = default_voice_id.strip() or "zh-CN-XiaoxiaoNeural"
        self._codecs = codecs
        self._timeout_s = max(5.0, float(timeout_s))

    def _select_voice(self, text: str, voice_id: str | None = None) -> str:
        """按显式音色或文本语种自动选配高质量神经网络音色。"""
        explicit = (voice_id or "").strip()
        # 显式传入 auto 时始终按文本语种动态选配，不被实例固定默认音色覆盖
        if explicit.lower() == "auto":
            if _has_japanese_kana(text):
                return "ja-JP-NanamiNeural"
            if _has_han_char(text):
                return "zh-CN-XiaoxiaoNeural"
            return "en-US-AriaNeural"
        eff_voice = explicit or self._default_voice
        if eff_voice.lower() in {"alloy", "default", "auto"}:
            if self._default_voice.lower() not in {"alloy", "default", "auto"}:
                return self._default_voice
            if _has_japanese_kana(text):
                return "ja-JP-NanamiNeural"
            if _has_han_char(text):
                return "zh-CN-XiaoxiaoNeural"
            return "en-US-AriaNeural"
        return eff_voice

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        try:
            import edge_tts  # type: ignore[import-not-found]
        except ImportError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                "未安装 edge-tts，请执行 pip install \"botbod-hub[voice]\" 或 pip install edge-tts",
            ) from exc

        eff_voice = self._select_voice(validation.cleaned_text, voice_id)

        chunks: list[bytes] = []
        total = 0
        try:
            communicate = edge_tts.Communicate(validation.cleaned_text, voice=eff_voice)
            async for item in communicate.stream():
                if item.get("type") == "audio":
                    data = item.get("data")
                    if isinstance(data, bytes) and data:
                        total += len(data)
                        if total > MAX_TTS_STREAM_BYTES:
                            raise MediaPipelineError(
                                MediaErrorCode.PAYLOAD_TOO_LARGE,
                                f"edge-tts 输出流超过 {MAX_TTS_STREAM_BYTES} 字节上限",
                            )
                        chunks.append(data)
        except MediaPipelineError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"edge-tts 合成语音失败: {exc}",
            ) from exc

        mp3_bytes = b"".join(chunks)
        if not mp3_bytes:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "edge-tts 未返回有效音频字节",
            )

        if codec_id == "mp3":
            return SynthesizedAudio(
                audio_bytes=mp3_bytes,
                mime_type="audio/mpeg",
                codec="mp3",
                engine_id=self.engine_id,
                voice_id=eff_voice,
                sample_rate_hz=24000,
                duration_ms=max(200, len(validation.cleaned_text) * 180),
                text_sha256=validation.text_sha256,
                sanitized_text=validation.cleaned_text,
                sanitized_text_bytes=validation.utf8_bytes,
            )

        pcm_bytes = await decode_audio_with_ffmpeg(
            mp3_bytes,
            input_format="mp3",
            sample_rate_hz=sample_rate_hz,
            channels=1,
            timeout_s=self._timeout_s,
        )
        out_bytes, out_mime = _pcm_to_target_format(
            pcm_bytes,
            sample_rate_hz=sample_rate_hz,
            target_codec_id=codec_id,
            codecs=self._codecs,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=eff_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=_estimate_pcm_duration_ms(pcm_bytes, sample_rate_hz, 1),
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


class OpenAiCompatibleTtsEngine:
    """兼容 OpenAI /v1/audio/speech 协议的开源/云端通用 TTS 引擎。

    一套实现即可对接开源自托管 Kokoro-FastAPI、CosyVoice、Fish Speech、
    GPT-SoVITS、ChatTTS、Speaches 以及各类兼容语音接口。
    """

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str | None = None,
        model: str = "tts-1",
        default_voice_id: str = "alloy",
        engine_id: str = "openai-compatible",
        codecs: CodecRegistry | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self.endpoint = _resolve_openai_endpoint(api_base, "/audio/speech")
        self._api_key = (api_key or "").strip()
        self._model = model.strip() or "tts-1"
        raw_default = default_voice_id.strip()
        self._default_voice = (
            "alloy" if raw_default.lower() in {"", "auto", "default"} else raw_default
        )
        self._codecs = codecs
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)
        self._timeout_s = max(5.0, float(timeout_s))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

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
        raw_voice = (voice_id or "").strip()
        eff_voice = (
            self._default_voice
            if raw_voice.lower() in {"", "auto", "default"}
            else raw_voice
        )
        remote_fmt = "mp3" if codec_id == "mp3" else "wav"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload = {
            "model": self._model,
            "input": validation.cleaned_text,
            "voice": eff_voice,
            "response_format": remote_fmt,
        }
        try:
            resp = await self._client.post(self.endpoint, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"兼容 TTS 服务请求超时: {exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
                f"兼容 TTS 服务不可达: {exc}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"兼容 TTS 服务返回状态码 {resp.status_code}: {resp.text[:200]}",
            )
        raw = resp.content
        if not raw:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "兼容 TTS 服务返回空音频载荷",
            )
        if len(raw) > MAX_TTS_STREAM_BYTES:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"兼容 TTS 输出超出 {MAX_TTS_STREAM_BYTES} 字节上限",
            )

        if codec_id == "mp3":
            return SynthesizedAudio(
                audio_bytes=raw,
                mime_type=default_mime,
                codec="mp3",
                engine_id=self.engine_id,
                voice_id=eff_voice,
                sample_rate_hz=sample_rate_hz,
                duration_ms=max(200, len(validation.cleaned_text) * 180),
                text_sha256=validation.text_sha256,
                sanitized_text=validation.cleaned_text,
                sanitized_text_bytes=validation.utf8_bytes,
            )

        # 若返回 WAV 则纯标准库解包并按需重采样；否则用 ffmpeg 转成目标单声道 PCM16LE
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
            pcm = WavCodecPlugin().decode(raw)
            raw_pcm = pcm.pcm_bytes
            if pcm.channels != 1:
                raw_pcm = remix_channels_pcm16le(raw_pcm, pcm.channels, 1)
            if pcm.sample_rate_hz != sample_rate_hz:
                raw_pcm = resample_pcm16le(raw_pcm, pcm.sample_rate_hz, sample_rate_hz, 1)
        else:
            raw_pcm = await decode_audio_with_ffmpeg(
                raw,
                sample_rate_hz=sample_rate_hz,
                channels=1,
                timeout_s=self._timeout_s,
            )

        out_bytes, out_mime = _pcm_to_target_format(
            raw_pcm,
            sample_rate_hz=sample_rate_hz,
            target_codec_id=codec_id,
            codecs=self._codecs,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=eff_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=_estimate_pcm_duration_ms(raw_pcm, sample_rate_hz, 1),
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


class SystemLocalTtsEngine:
    """跨平台零联网纯离线宿主机 TTS 兜底引擎（macOS say / Linux piper & espeak-ng）。"""

    def __init__(
        self,
        *,
        default_voice_id: str | None = None,
        piper_model_path: str | None = None,
        engine_id: str = "system-local",
        codecs: CodecRegistry | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._default_voice = (default_voice_id or "").strip()
        self._piper_model_path = (
            piper_model_path or os.environ.get("BOTBOD_PIPER_MODEL_PATH", "")
        ).strip()
        self._codecs = codecs
        self._timeout_s = max(5.0, float(timeout_s))

    async def _run_cmd(
        self,
        cmd: list[str],
        *,
        stdin_bytes: bytes | None = None,
    ) -> tuple[bytes, bytes]:
        stdin_pipe = (
            asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=stdin_pipe,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=self._timeout_s,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                f"本机离线 TTS 命令超时: {cmd[0]}",
            ) from exc
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="ignore").strip()[:200]
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"本机离线 TTS 命令失败 ({cmd[0]}): {err_msg}",
            )
        return stdout, stderr

    async def _synth_to_pcm16le(
        self,
        text: str,
        *,
        sample_rate_hz: int,
        voice_id: str | None,
    ) -> tuple[bytes, str]:
        eff_voice = (voice_id or "").strip() or self._default_voice
        eff_lower = eff_voice.lower()
        # 过滤云端/OpenAI/Edge 音色名（如 zh-CN-XiaoxiaoNeural），避免误落系统默认声
        if (
            eff_lower
            in {
                "alloy",
                "echo",
                "fable",
                "onyx",
                "nova",
                "shimmer",
                "ash",
                "coral",
                "sage",
                "default",
                "auto",
            }
            or "neural" in eff_lower
            or bool(re.match(r"^[a-z]{2,3}[-_][a-z]{2}[-_]", eff_lower))
        ):
            eff_voice = ""

        # 1. 优先支持跨平台开源神经网络离线引擎 Piper（若配置了模型路径且宿主机已安装 piper）
        piper_bin = shutil.which("piper")
        if piper_bin and self._piper_model_path and Path(self._piper_model_path).is_file():
            with tempfile.TemporaryDirectory(prefix="botbod-piper-") as td:
                wav_path = Path(td) / "out.wav"
                await self._run_cmd(
                    [piper_bin, "--model", self._piper_model_path, "--output_file", str(wav_path)],
                    stdin_bytes=(text + "\n").encode("utf-8"),
                )
                pcm = WavCodecPlugin().decode(wav_path.read_bytes())
                raw_pcm = pcm.pcm_bytes
                if pcm.channels != 1:
                    raw_pcm = remix_channels_pcm16le(raw_pcm, pcm.channels, 1)
                if pcm.sample_rate_hz != sample_rate_hz:
                    raw_pcm = resample_pcm16le(raw_pcm, pcm.sample_rate_hz, sample_rate_hz, 1)
                return raw_pcm, Path(self._piper_model_path).stem

        # 2. macOS 原生离线人声（say + 原生 afconvert/ffmpeg，零三方依赖）
        say_bin = shutil.which("say")
        if platform.system() == "Darwin" and say_bin:
            if _has_japanese_kana(text):
                lang_voice = "Kyoko"
            elif _has_han_char(text):
                lang_voice = "Tingting"
            else:
                lang_voice = "Samantha"
            chosen_voice = eff_voice or lang_voice
            with tempfile.TemporaryDirectory(prefix="botbod-say-") as td:
                aiff_path = Path(td) / "out.aiff"
                wav_path = Path(td) / "out.wav"
                cmd = [say_bin, "-v", chosen_voice, "-o", str(aiff_path), text]
                try:
                    await self._run_cmd(cmd)
                except MediaPipelineError:
                    # 优先回退对应语种标准普通话/日/英本地音色，仍失败才兜底系统默认音色
                    if chosen_voice != lang_voice:
                        try:
                            chosen_voice = lang_voice
                            await self._run_cmd(
                                [say_bin, "-v", chosen_voice, "-o", str(aiff_path), text]
                            )
                        except MediaPipelineError:
                            chosen_voice = "system-default"
                            await self._run_cmd([say_bin, "-o", str(aiff_path), text])
                    else:
                        chosen_voice = "system-default"
                        await self._run_cmd([say_bin, "-o", str(aiff_path), text])

                afconvert_bin = shutil.which("afconvert")
                if afconvert_bin:
                    await self._run_cmd(
                        [
                            afconvert_bin,
                            "-f",
                            "WAVE",
                            "-d",
                            f"LEI16@{sample_rate_hz}",
                            "-c",
                            "1",
                            str(aiff_path),
                            str(wav_path),
                        ]
                    )
                    pcm = WavCodecPlugin().decode(wav_path.read_bytes())
                    return pcm.pcm_bytes, chosen_voice

                raw_pcm = await decode_audio_with_ffmpeg(
                    aiff_path.read_bytes(),
                    sample_rate_hz=sample_rate_hz,
                    channels=1,
                    timeout_s=self._timeout_s,
                )
                return raw_pcm, chosen_voice

        # 3. Linux / Docker 开源离线命令行兜底（espeak-ng / espeak）
        espeak_bin = shutil.which("espeak-ng") or shutil.which("espeak")
        if espeak_bin:
            if eff_voice:
                chosen_voice = eff_voice
            elif _has_japanese_kana(text):
                chosen_voice = "ja"
            elif _has_han_char(text):
                chosen_voice = "cmn"
            else:
                chosen_voice = "en"
            with tempfile.TemporaryDirectory(prefix="botbod-espeak-") as td:
                wav_path = Path(td) / "out.wav"
                await self._run_cmd([espeak_bin, "-v", chosen_voice, "-w", str(wav_path), text])
                pcm = WavCodecPlugin().decode(wav_path.read_bytes())
                raw_pcm = pcm.pcm_bytes
                if pcm.channels != 1:
                    raw_pcm = remix_channels_pcm16le(raw_pcm, pcm.channels, 1)
                if pcm.sample_rate_hz != sample_rate_hz:
                    raw_pcm = resample_pcm16le(raw_pcm, pcm.sample_rate_hz, sample_rate_hz, 1)
                return raw_pcm, chosen_voice

        raise MediaPipelineError(
            MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
            "当前宿主机未检测到可用离线 TTS（piper / macOS say / espeak-ng），"
            "请安装 piper、切换 edge-tts 或配置 openai-compatible TTS 服务",
        )

    async def synthesize(
        self,
        *,
        validation: TtsTextValidation,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        voice_id: str | None = None,
    ) -> SynthesizedAudio:
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        pcm_bytes, actual_voice = await self._synth_to_pcm16le(
            validation.cleaned_text,
            sample_rate_hz=sample_rate_hz,
            voice_id=voice_id,
        )
        out_bytes, out_mime = _pcm_to_target_format(
            pcm_bytes,
            sample_rate_hz=sample_rate_hz,
            target_codec_id=codec_id,
            codecs=self._codecs,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=actual_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=_estimate_pcm_duration_ms(pcm_bytes, sample_rate_hz, 1),
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


__all__ = [
    "EdgeTtsEngine",
    "FasterWhisperSttEngine",
    "OpenAiCompatibleSttEngine",
    "OpenAiCompatibleTtsEngine",
    "SystemLocalTtsEngine",
    "decode_audio_with_ffmpeg",
    "find_ffmpeg_binary",
]
