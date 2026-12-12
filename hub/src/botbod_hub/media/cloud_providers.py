"""2026 主流云端语音 API 引擎集合（Google Gemini、阿里云百炼通义、xAI Grok Voice）。

全部基于纯异步 httpx 实现，零额外重型 SDK 依赖，支持单 API 密钥同时驱动 STT 与 TTS。
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import httpx

from botbod_hub.media.codecs import CodecRegistry
from botbod_hub.media.codecs.wav import WavCodecPlugin, pack_pcm16_to_wav
from botbod_hub.media.engines import normalize_output_format, validate_sample_rate_hz
from botbod_hub.media.errors import MAX_TTS_STREAM_BYTES, MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import (
    AudioInfo,
    PcmAudio,
    SynthesizedAudio,
    TranscriptResult,
    TtsTextValidation,
)
from botbod_hub.media.providers import (
    _estimate_pcm_duration_ms,
    _pcm_to_target_format,
    decode_audio_with_ffmpeg,
)
from botbod_hub.media.resample import remix_channels_pcm16le, resample_pcm16le

DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_STT_MODEL = "gemini-transcribe-1"
DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
DEFAULT_GEMINI_TTS_VOICE = "Kore"

DEFAULT_DASHSCOPE_API_BASE = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_DASHSCOPE_STT_MODEL = "qwen-audio-3.1-asr-flash-message"
DEFAULT_DASHSCOPE_TTS_MODEL = "qwen-audio-3.1-tts-flash"
DEFAULT_DASHSCOPE_TTS_VOICE = "longanhuan_v3.1"

DEFAULT_OPENAI_API_BASE = "https://api.openai.com/v1"
DEFAULT_OPENAI_STT_MODEL = "gpt-transcribe"
DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
DEFAULT_OPENAI_TTS_VOICE = "marin"

DEFAULT_XAI_API_BASE = "https://api.x.ai/v1"
DEFAULT_XAI_STT_MODEL = "grok-voice-transcribe-2.0"
DEFAULT_XAI_TTS_MODEL = "grok-tts"
DEFAULT_XAI_TTS_VOICE = "eve"

CLOUD_VOICE_PRESETS: dict[str, dict[str, Any]] = {
    "gemini": {
        "id": "gemini",
        "label": "Google Gemini",
        "stt_engine": "gemini",
        "tts_engine": "gemini",
        "stt_api_base": DEFAULT_GEMINI_API_BASE,
        "tts_api_base": DEFAULT_GEMINI_API_BASE,
        "stt_model": DEFAULT_GEMINI_STT_MODEL,
        "tts_model": DEFAULT_GEMINI_TTS_MODEL,
        "tts_voice": DEFAULT_GEMINI_TTS_VOICE,
        "voices": ["Kore", "Puck", "Charon", "Aoede", "Fenrir"],
    },
    "aliyun-bailian": {
        "id": "aliyun-bailian",
        "label": "阿里云百炼（通义）",
        "stt_engine": "aliyun-bailian",
        "tts_engine": "aliyun-bailian",
        "stt_api_base": DEFAULT_DASHSCOPE_API_BASE,
        "tts_api_base": DEFAULT_DASHSCOPE_API_BASE,
        "stt_model": DEFAULT_DASHSCOPE_STT_MODEL,
        "tts_model": DEFAULT_DASHSCOPE_TTS_MODEL,
        "tts_voice": DEFAULT_DASHSCOPE_TTS_VOICE,
        "voices": ["longanhuan_v3.1", "longxiaochun_v3.1", "Cherry", "Ethan"],
    },
    "openai": {
        "id": "openai",
        "label": "OpenAI",
        "stt_engine": "openai",
        "tts_engine": "openai",
        "stt_api_base": DEFAULT_OPENAI_API_BASE,
        "tts_api_base": DEFAULT_OPENAI_API_BASE,
        "stt_model": DEFAULT_OPENAI_STT_MODEL,
        "tts_model": DEFAULT_OPENAI_TTS_MODEL,
        "tts_voice": DEFAULT_OPENAI_TTS_VOICE,
        "voices": ["marin", "cedar", "coral", "alloy", "nova", "sage"],
    },
    "xai": {
        "id": "xai",
        "label": "xAI (Grok Voice)",
        "stt_engine": "xai",
        "tts_engine": "xai",
        "stt_api_base": DEFAULT_XAI_API_BASE,
        "tts_api_base": DEFAULT_XAI_API_BASE,
        "stt_model": DEFAULT_XAI_STT_MODEL,
        "tts_model": DEFAULT_XAI_TTS_MODEL,
        "tts_voice": DEFAULT_XAI_TTS_VOICE,
        "voices": ["eve", "ara", "rex", "sal", "leo"],
    },
}

_RATE_PARAM_RE = re.compile(r"(?:^|;)\s*rate=(\d+)", re.IGNORECASE)
_CHANNELS_PARAM_RE = re.compile(r"(?:^|;)\s*channels=(\d+)", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(
    r"(?i)(Bearer\s+[^\s\"',;]+|x-goog-api-key[:=]\s*[^\s\"',;]+|"
    r"[?&]key=[^&\s\"']+|(?:sk|xai|AIza)[A-Za-z0-9_\-]{8,})"
)


def _sanitize_error_text(text: str, *, max_chars: int = 240) -> str:
    """纯标准库错误摘要脱敏（避免媒体层反向依赖安全模块），防止泄露云端密钥。"""
    redacted = _SECRET_TOKEN_RE.sub("[REDACTED]", text or "")
    redacted = " ".join(redacted.split())
    return redacted[:max_chars]


def _pack_upload_wav(
    audio_bytes: bytes,
    *,
    mime_type: str,
    pcm: PcmAudio,
    audio_info: AudioInfo,
) -> tuple[bytes, str, str]:
    """将裸 PCM 或解码后音频统一封装为标准 WAV，确保所有云端 STT 服务端兼容。"""
    if pcm.pcm_bytes and audio_info.codec in ("pcm16le", "sbc", "wav"):
        wav_bytes = pack_pcm16_to_wav(
            pcm.pcm_bytes,
            sample_rate_hz=pcm.sample_rate_hz,
            channels=pcm.channels,
        )
        return wav_bytes, "audio.wav", "audio/wav"
    ext = "wav" if "wav" in mime_type else ("mp3" if "mpeg" in mime_type else "wav")
    return audio_bytes, f"audio.{ext}", (mime_type or "audio/wav")


def _extract_pcm_rate_and_channels(mime_type: str, default_rate: int = 24000) -> tuple[int, int]:
    """从 audio/L16;codec=pcm;rate=24000 等 MIME 参数解析采样率与声道数。"""
    rate_m = _RATE_PARAM_RE.search(mime_type or "")
    ch_m = _CHANNELS_PARAM_RE.search(mime_type or "")
    rate = int(rate_m.group(1)) if rate_m else default_rate
    channels = int(ch_m.group(1)) if ch_m else 1
    if rate < 8000 or rate > 96000:
        rate = default_rate
    if channels not in (1, 2):
        channels = 1
    return rate, channels


async def _normalize_remote_audio(
    raw_audio: bytes,
    *,
    remote_mime: str,
    target_codec_id: str,
    sample_rate_hz: int,
    codecs: CodecRegistry,
    timeout_s: float,
) -> tuple[bytes, str, int]:
    """将云端返回的原始音频（PCM / WAV / MP3）统一归一化到目标编码与采样率。"""
    if not raw_audio:
        raise MediaPipelineError(MediaErrorCode.MEDIA_BACKEND_ERROR, "云端 TTS 返回空音频流")
    if len(raw_audio) > MAX_TTS_STREAM_BYTES:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"云端 TTS 返回音频超过 {MAX_TTS_STREAM_BYTES} 字节上限",
        )

    low_mime = (remote_mime or "").strip().lower()
    is_mp3 = "mpeg" in low_mime or "mp3" in low_mime or raw_audio[:3] == b"ID3"
    if target_codec_id == "mp3" and is_mp3:
        est_ms = max(100, int(round(len(raw_audio) / 16.0)))
        return raw_audio, "audio/mpeg", est_ms

    if "l16" in low_mime or "audio/pcm" in low_mime:
        src_rate, src_ch = _extract_pcm_rate_and_channels(low_mime, default_rate=24000)
        raw_pcm = raw_audio
        if src_ch != 1:
            raw_pcm = remix_channels_pcm16le(raw_pcm, src_ch, 1)
        if src_rate != sample_rate_hz:
            raw_pcm = resample_pcm16le(raw_pcm, src_rate, sample_rate_hz, 1)
    elif raw_audio[:4] == b"RIFF" and raw_audio[8:12] == b"WAVE":
        decoded = WavCodecPlugin().decode(raw_audio)
        raw_pcm = decoded.pcm_bytes
        if decoded.channels != 1:
            raw_pcm = remix_channels_pcm16le(raw_pcm, decoded.channels, 1)
        if decoded.sample_rate_hz != sample_rate_hz:
            raw_pcm = resample_pcm16le(raw_pcm, decoded.sample_rate_hz, sample_rate_hz, 1)
    else:
        in_fmt = "mp3" if is_mp3 else None
        raw_pcm = await decode_audio_with_ffmpeg(
            raw_audio,
            input_format=in_fmt,
            sample_rate_hz=sample_rate_hz,
            channels=1,
            timeout_s=timeout_s,
        )

    out_bytes, out_mime = _pcm_to_target_format(
        raw_pcm,
        sample_rate_hz=sample_rate_hz,
        target_codec_id=target_codec_id,
        codecs=codecs,
    )
    duration_ms = _estimate_pcm_duration_ms(raw_pcm, sample_rate_hz, 1)
    return out_bytes, out_mime, duration_ms


def _resolve_cloud_voice(
    voice_id: str | None,
    default_voice_id: str,
    fallback_voice: str,
) -> str:
    """将 auto / default / 空音色安全归一为云端厂商支持的合法默认音色。"""
    placeholder = {"", "auto", "default"}
    explicit = (voice_id or "").strip()
    if explicit.lower() not in placeholder:
        return explicit
    configured = (default_voice_id or "").strip()
    if configured.lower() not in placeholder:
        return configured
    return fallback_voice


def _normalize_cloud_stt_lang(raw: str | None) -> str:
    """将空串、auto、detect、multilingual 归一为空串以启用云端自动语种识别。"""
    cleaned = (raw or "").strip()
    if cleaned.lower() in {"", "auto", "detect", "multilingual"}:
        return ""
    return cleaned


def _require_api_key(api_key: str, provider_label: str) -> str:
    clean = (api_key or "").strip()
    if not clean:
        raise MediaPipelineError(
            MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE,
            f"{provider_label} 未配置 API 密钥，请在控制台语音设置中填入密钥后保存",
        )
    return clean


# =====================================================================
# 1. Google Gemini（gemini-transcribe-1 / gemini-3.8-flash-tts）
# =====================================================================


class GeminiSttEngine:
    """Google Gemini 原生 REST 语音转写引擎（默认 gemini-transcribe-1）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        model: str | None = None,
        default_language: str | None = None,
        engine_id: str = "gemini",
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_GEMINI_API_BASE).strip().rstrip("/")
        self._model = (model or DEFAULT_GEMINI_STT_MODEL).strip() or DEFAULT_GEMINI_STT_MODEL
        self._default_language = (default_language or "").strip() or None
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @staticmethod
    def _build_transcription_prompt(language: str | None) -> str:
        """按目标语言生成逐字转写提示词，避免非中文场景硬编码中文提示词。"""
        raw_lang = (language or "").strip()
        eff_lang = "" if raw_lang.lower() in {"", "auto", "detect", "multilingual"} else raw_lang
        if eff_lang and eff_lang.lower().startswith("zh"):
            return (
                f"请逐字准确转写这段音频（优先语种：{eff_lang}）。"
                "只输出纯转写文本，不要回答问题，不要添加任何解释或前缀。"
            )
        if eff_lang:
            return (
                f"Transcribe this audio verbatim with high accuracy "
                f"(preferred language: {eff_lang}). "
                "Output only the raw transcript text without answering, "
                "explaining, or adding prefixes."
            )
        return (
            "Transcribe this audio verbatim in its original spoken language. "
            "Output only the raw transcript text without answering, "
            "explaining, or adding prefixes."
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
        api_key = _require_api_key(self._api_key, "Google Gemini STT")
        wav_bytes, _, upload_mime = _pack_upload_wav(
            audio_bytes, mime_type=mime_type, pcm=pcm, audio_info=audio_info
        )
        raw_lang = (language or self._default_language or "").strip()
        eff_lang = "" if raw_lang.lower() in {"", "auto", "detect", "multilingual"} else raw_lang
        prompt = self._build_transcription_prompt(eff_lang)
        url = f"{self._api_base}/models/{self._model}:generateContent"
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {
                            "inlineData": {
                                "mimeType": upload_mime,
                                "data": base64.b64encode(wav_bytes).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0},
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        try:
            resp = await self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "Google Gemini STT 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"Google Gemini STT 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"Google Gemini STT 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "Google Gemini STT 响应不是合法 JSON",
            ) from exc

        parts_text: list[str] = []
        candidates = data.get("candidates") if isinstance(data, Mapping) else None
        if isinstance(candidates, list) and candidates:
            content = candidates[0].get("content") if isinstance(candidates[0], Mapping) else None
            parts = content.get("parts") if isinstance(content, Mapping) else None
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                        parts_text.append(part["text"].strip())

        text = " ".join(p for p in parts_text if p).strip()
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
            language=eff_lang or "auto",
            metadata={"model": self._model},
        )


class GeminiTtsEngine:
    """Google Gemini 原生 REST 语音合成引擎（默认 gemini-3.8-flash-tts）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        model: str | None = None,
        default_voice_id: str | None = None,
        engine_id: str = "gemini",
        codecs: CodecRegistry | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_GEMINI_API_BASE).strip().rstrip("/")
        self._model = (model or DEFAULT_GEMINI_TTS_MODEL).strip() or DEFAULT_GEMINI_TTS_MODEL
        self._default_voice_id = _resolve_cloud_voice(
            default_voice_id, DEFAULT_GEMINI_TTS_VOICE, DEFAULT_GEMINI_TTS_VOICE
        )
        self._codecs = codecs or CodecRegistry()
        self._timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)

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
        api_key = _require_api_key(self._api_key, "Google Gemini TTS")
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        eff_voice = _resolve_cloud_voice(
            voice_id, self._default_voice_id, DEFAULT_GEMINI_TTS_VOICE
        )

        url = f"{self._api_base}/models/{self._model}:generateContent"
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": validation.cleaned_text}],
                }
            ],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": eff_voice,
                        }
                    }
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        try:
            resp = await self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "Google Gemini TTS 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"Google Gemini TTS 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"Google Gemini TTS 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "Google Gemini TTS 响应不是合法 JSON",
            ) from exc

        raw_audio = b""
        remote_mime = "audio/L16;codec=pcm;rate=24000"
        candidates = data.get("candidates") if isinstance(data, Mapping) else None
        if isinstance(candidates, list) and candidates:
            content = candidates[0].get("content") if isinstance(candidates[0], Mapping) else None
            parts = content.get("parts") if isinstance(content, Mapping) else None
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, Mapping):
                        continue
                    inline = part.get("inlineData") or part.get("inline_data")
                    if isinstance(inline, Mapping) and isinstance(inline.get("data"), str):
                        raw_audio = base64.b64decode(inline["data"])
                        remote_mime = str(
                            inline.get("mimeType") or inline.get("mime_type") or remote_mime
                        )
                        break

        out_bytes, out_mime, duration_ms = await _normalize_remote_audio(
            raw_audio,
            remote_mime=remote_mime,
            target_codec_id=codec_id,
            sample_rate_hz=sample_rate_hz,
            codecs=self._codecs,
            timeout_s=self._timeout_s,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=eff_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=duration_ms,
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


# =====================================================================
# 2. 阿里云百炼（通义 DashScope：Qwen-Audio 3.1 ASR / TTS / CosyVoice v3.5）
# =====================================================================


def _extract_dashscope_text(data: Mapping[str, Any]) -> str:
    output = data.get("output")
    if not isinstance(output, Mapping):
        return ""
    if isinstance(output.get("text"), str) and output["text"].strip():
        return output["text"].strip()
    choices = output.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        msg = choices[0].get("message")
        if isinstance(msg, Mapping):
            content = msg.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                chunks: list[str] = []
                for item in content:
                    if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                        chunks.append(item["text"].strip())
                return " ".join(c for c in chunks if c).strip()
    return ""


class DashScopeSttEngine:
    """阿里云百炼（通义）语音识别引擎（默认 qwen-audio-3.1-asr-flash-message）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        model: str | None = None,
        default_language: str | None = None,
        engine_id: str = "aliyun-bailian",
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_DASHSCOPE_API_BASE).strip().rstrip("/")
        self._model = (model or DEFAULT_DASHSCOPE_STT_MODEL).strip() or DEFAULT_DASHSCOPE_STT_MODEL
        self._default_language = (default_language or "").strip() or None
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
        api_key = _require_api_key(self._api_key, "阿里云百炼 STT")
        wav_bytes, _, upload_mime = _pack_upload_wav(
            audio_bytes, mime_type=mime_type, pcm=pcm, audio_info=audio_info
        )
        eff_lang = _normalize_cloud_stt_lang(language) or _normalize_cloud_stt_lang(
            self._default_language
        )
        data_uri = f"data:{upload_mime};base64,{base64.b64encode(wav_bytes).decode('ascii')}"
        url = f"{self._api_base}/services/aigc/multimodal-generation/generation"
        hints = [eff_lang] if eff_lang else ["en", "zh"]
        if "en" not in hints:
            hints.append("en")
        prompt_text = GeminiSttEngine._build_transcription_prompt(eff_lang)
        payload = {
            "model": self._model,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": data_uri}},
                            {"text": prompt_text},
                        ],
                    }
                ]
            },
            "parameters": {"language_hints": hints},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = await self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "阿里云百炼 STT 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"阿里云百炼 STT 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"阿里云百炼 STT 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "阿里云百炼 STT 响应不是合法 JSON",
            ) from exc

        text = _extract_dashscope_text(data) if isinstance(data, Mapping) else ""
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
            language=eff_lang or "auto",
            metadata={"model": self._model},
        )


class DashScopeTtsEngine:
    """阿里云百炼（通义）语音合成引擎（支持 qwen-audio-3.1-tts-flash / cosyvoice-v3.5-flash）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        model: str | None = None,
        default_voice_id: str | None = None,
        engine_id: str = "aliyun-bailian",
        codecs: CodecRegistry | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_DASHSCOPE_API_BASE).strip().rstrip("/")
        self._model = (model or DEFAULT_DASHSCOPE_TTS_MODEL).strip() or DEFAULT_DASHSCOPE_TTS_MODEL
        self._default_voice_id = _resolve_cloud_voice(
            default_voice_id, DEFAULT_DASHSCOPE_TTS_VOICE, DEFAULT_DASHSCOPE_TTS_VOICE
        )
        self._codecs = codecs or CodecRegistry()
        self._timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)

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
        api_key = _require_api_key(self._api_key, "阿里云百炼 TTS")
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        eff_voice = _resolve_cloud_voice(
            voice_id, self._default_voice_id, DEFAULT_DASHSCOPE_TTS_VOICE
        )

        req_fmt = "mp3" if codec_id == "mp3" else "wav"
        url = f"{self._api_base}/services/audio/tts/SpeechSynthesizer"
        payload = {
            "model": self._model,
            "input": {
                "text": validation.cleaned_text,
                "voice": eff_voice,
                "format": req_fmt,
                "sample_rate": 24000 if req_fmt == "mp3" else sample_rate_hz,
            },
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = await self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "阿里云百炼 TTS 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"阿里云百炼 TTS 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"阿里云百炼 TTS 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )

        resp_ct = (resp.headers.get("content-type") or "").lower()
        raw_audio = b""
        remote_mime = resp_ct or ("audio/mpeg" if req_fmt == "mp3" else "audio/wav")
        if "application/json" in resp_ct:
            try:
                body = resp.json()
            except ValueError as exc:
                raise MediaPipelineError(
                    MediaErrorCode.MEDIA_BACKEND_ERROR,
                    "阿里云百炼 TTS JSON 响应解析失败",
                ) from exc
            audio_obj = (
                body.get("output", {}).get("audio")
                if isinstance(body, Mapping) and isinstance(body.get("output"), Mapping)
                else None
            )
            if isinstance(audio_obj, Mapping):
                if isinstance(audio_obj.get("data"), str) and audio_obj["data"].strip():
                    raw_audio = base64.b64decode(audio_obj["data"])
                    remote_mime = "audio/wav" if raw_audio[:4] == b"RIFF" else "audio/mpeg"
                elif isinstance(audio_obj.get("url"), str) and audio_obj["url"].strip():
                    audio_url = audio_obj["url"].strip()
                    parsed_u = urlparse(audio_url)
                    if parsed_u.scheme.lower() != "https":
                        raise MediaPipelineError(
                            MediaErrorCode.MEDIA_BACKEND_ERROR,
                            "出于安全策略，拒绝下载非 HTTPS 的云端 TTS 音频链接",
                        )
                    dl = await self._client.get(audio_url)
                    if dl.status_code >= 400:
                        raise MediaPipelineError(
                            MediaErrorCode.MEDIA_BACKEND_ERROR,
                            f"拉取阿里云百炼合成音频失败 ({dl.status_code})",
                        )
                    raw_audio = dl.content
                    remote_mime = (dl.headers.get("content-type") or remote_mime).lower()
        else:
            raw_audio = resp.content

        out_bytes, out_mime, duration_ms = await _normalize_remote_audio(
            raw_audio,
            remote_mime=remote_mime,
            target_codec_id=codec_id,
            sample_rate_hz=sample_rate_hz,
            codecs=self._codecs,
            timeout_s=self._timeout_s,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=eff_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=duration_ms,
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


# =====================================================================
# 3. xAI（Grok Voice：/v1/stt 与 /v1/tts）
# =====================================================================


class XaiSttEngine:
    """xAI Grok Voice 语音转写引擎（POST /v1/stt，默认 grok-voice-transcribe-2.0）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        model: str | None = None,
        default_language: str | None = None,
        engine_id: str = "xai",
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_XAI_API_BASE).strip().rstrip("/")
        self._model = (model or DEFAULT_XAI_STT_MODEL).strip() or DEFAULT_XAI_STT_MODEL
        self._default_language = (default_language or "").strip() or None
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
        api_key = _require_api_key(self._api_key, "xAI Grok Voice STT")
        upload_bytes, filename, upload_mime = _pack_upload_wav(
            audio_bytes, mime_type=mime_type, pcm=pcm, audio_info=audio_info
        )
        eff_lang = _normalize_cloud_stt_lang(language) or _normalize_cloud_stt_lang(
            self._default_language
        )
        endpoint = (
            self._api_base if self._api_base.endswith("/stt") else f"{self._api_base}/stt"
        )
        form_data: dict[str, str] = {
            "model": self._model,
            "response_format": "json",
        }
        if eff_lang:
            form_data["language"] = eff_lang
        headers = {"Authorization": f"Bearer {api_key}"}

        try:
            resp = await self._client.post(
                endpoint,
                data=form_data,
                files={"file": (filename, upload_bytes, upload_mime)},
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "xAI Grok Voice STT 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"xAI Grok Voice STT 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"xAI Grok Voice STT 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "xAI Grok Voice STT 响应不是合法 JSON",
            ) from exc

        text = str(data.get("text") or "").strip() if isinstance(data, Mapping) else ""
        detected_lang = (
            str(data.get("language") or eff_lang or "auto")
            if isinstance(data, Mapping)
            else (eff_lang or "auto")
        )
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
            language=detected_lang,
            metadata={"model": self._model},
        )


class XaiTtsEngine:
    """xAI Grok Voice 语音合成引擎（POST /v1/tts，内置 eve/ara/rex/sal/leo 音色）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        default_voice_id: str | None = None,
        default_language: str | None = None,
        engine_id: str = "xai",
        codecs: CodecRegistry | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.engine_id = engine_id
        self._api_key = (api_key or "").strip()
        self._api_base = (api_base or DEFAULT_XAI_API_BASE).strip().rstrip("/")
        self._default_voice_id = _resolve_cloud_voice(
            default_voice_id, DEFAULT_XAI_TTS_VOICE, DEFAULT_XAI_TTS_VOICE
        )
        self._default_language = _normalize_cloud_stt_lang(default_language) or "auto"
        self._codecs = codecs or CodecRegistry()
        self._timeout_s = timeout_s
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, timeout=timeout_s)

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
        api_key = _require_api_key(self._api_key, "xAI Grok Voice TTS")
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        eff_voice = _resolve_cloud_voice(
            voice_id, self._default_voice_id, DEFAULT_XAI_TTS_VOICE
        )

        endpoint = (
            self._api_base if self._api_base.endswith("/tts") else f"{self._api_base}/tts"
        )
        payload: dict[str, Any] = {
            "text": validation.cleaned_text,
            "voice_id": eff_voice,
        }
        if self._default_language and self._default_language != "auto":
            payload["language"] = self._default_language
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = await self._client.post(endpoint, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_ENGINE_TIMEOUT,
                "xAI Grok Voice TTS 请求超时",
            ) from exc
        except httpx.HTTPError as exc:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"xAI Grok Voice TTS 连接失败: {_sanitize_error_text(str(exc))}",
            ) from exc

        if resp.status_code >= 400:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                f"xAI Grok Voice TTS 返回错误状态码 {resp.status_code}: "
                f"{_sanitize_error_text(resp.text)}",
            )

        remote_mime = (resp.headers.get("content-type") or "audio/mpeg").lower()
        out_bytes, out_mime, duration_ms = await _normalize_remote_audio(
            resp.content,
            remote_mime=remote_mime,
            target_codec_id=codec_id,
            sample_rate_hz=sample_rate_hz,
            codecs=self._codecs,
            timeout_s=self._timeout_s,
        )
        return SynthesizedAudio(
            audio_bytes=out_bytes,
            mime_type=out_mime,
            codec=codec_id,
            engine_id=self.engine_id,
            voice_id=eff_voice,
            sample_rate_hz=sample_rate_hz,
            duration_ms=duration_ms,
            text_sha256=validation.text_sha256,
            sanitized_text=validation.cleaned_text,
            sanitized_text_bytes=validation.utf8_bytes,
        )


__all__ = [
    "CLOUD_VOICE_PRESETS",
    "DEFAULT_DASHSCOPE_API_BASE",
    "DEFAULT_DASHSCOPE_STT_MODEL",
    "DEFAULT_DASHSCOPE_TTS_MODEL",
    "DEFAULT_DASHSCOPE_TTS_VOICE",
    "DEFAULT_GEMINI_API_BASE",
    "DEFAULT_GEMINI_STT_MODEL",
    "DEFAULT_GEMINI_TTS_MODEL",
    "DEFAULT_GEMINI_TTS_VOICE",
    "DEFAULT_OPENAI_API_BASE",
    "DEFAULT_OPENAI_STT_MODEL",
    "DEFAULT_OPENAI_TTS_MODEL",
    "DEFAULT_OPENAI_TTS_VOICE",
    "DEFAULT_XAI_API_BASE",
    "DEFAULT_XAI_STT_MODEL",
    "DEFAULT_XAI_TTS_MODEL",
    "DEFAULT_XAI_TTS_VOICE",
    "DashScopeSttEngine",
    "DashScopeTtsEngine",
    "GeminiSttEngine",
    "GeminiTtsEngine",
    "XaiSttEngine",
    "XaiTtsEngine",
]
