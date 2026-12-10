"""BotBod 媒体管线统一异步门面（校验、线程卸载解码/重采样、STT/TTS 与流打断）。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from botbod_hub.config import HubConfig
from botbod_hub.media.codecs import CodecRegistry
from botbod_hub.media.codecs.base import check_audio_payload_bounds
from botbod_hub.media.config import MediaConfig
from botbod_hub.media.engines import (
    EngineRegistry,
    HttpSttEngine,
    HttpTtsEngine,
    normalize_output_format,
    validate_sample_rate_hz,
)
from botbod_hub.media.errors import (
    DEFAULT_STREAM_CHUNK_BYTES,
    MAX_TTS_STREAM_BYTES,
    MAX_VOICE_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import (
    AudioFormat,
    AudioInfo,
    PcmAudio,
    SynthesizedAudio,
    TranscriptResult,
)
from botbod_hub.media.resample import (
    remix_channels_pcm16le,
    resample_pcm16le,
    run_offloaded,
)
from botbod_hub.media.sanitizer import sanitize_tts_text
from botbod_hub.media.tts_store import TtsStreamStore

MAX_STAGED_IMAGE_BYTES: int = 2 * 1024 * 1024
MAX_STAGED_TEXT_BYTES: int = 4 * 1024 * 1024
MAX_STAGED_TOTAL_BYTES: int = 64 * 1024 * 1024
HUB_MEDIA_URI_PREFIX: str = "hub-media://"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_HUB_MEDIA_URI_RE = re.compile(r"^hub-media://([0-9a-f]{64})$")
_FRAME_ENCODED_TTS_FORMATS: frozenset[str] = frozenset({"opus", "lc3", "sbc"})


class MediaPipeline:
    """媒体编解码抽象与可插拔异步 STT/TTS 管线统一入口。"""

    def __init__(
        self,
        *,
        config: MediaConfig | None = None,
        codecs: CodecRegistry | None = None,
        engines: EngineRegistry | None = None,
        tts_store: TtsStreamStore | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config: MediaConfig = config or MediaConfig.from_hub_config(None)
        self.codecs: CodecRegistry = codecs or CodecRegistry(
            strict_sbc_crc=self.config.strict_sbc_crc,
            strict_opus_dtx=self.config.strict_opus_dtx,
        )
        self.engines: EngineRegistry = engines or EngineRegistry.from_media_config(
            self.config,
            codecs=self.codecs,
            http_client=http_client,
        )
        self.tts_store: TtsStreamStore = tts_store or TtsStreamStore()
        self._blob_lock = threading.Lock()
        self._staged_blobs: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
        self._staged_total_bytes: int = 0

    @classmethod
    def from_hub_config(
        cls,
        hub_config: HubConfig | None = None,
        *,
        env: Mapping[str, str] | None = None,
        overrides: Mapping[str, Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> MediaPipeline:
        """从全局 HubConfig 与环境变量构造完整 MediaPipeline。"""
        media_cfg = MediaConfig.from_hub_config(
            hub_config,
            env=env,
            overrides=overrides,
        )
        return cls(config=media_cfg, http_client=http_client)

    def validate_audio(
        self,
        audio_bytes: bytes,
        mime_type: str | None = None,
        *,
        codec_hint: str | None = None,
        format_hint: AudioFormat | None = None,
    ) -> AudioInfo:
        """同步校验入站音频体积、MIME 与容器/帧头合法性。"""
        plugin = self.codecs.resolve(
            mime_type=mime_type,
            codec_hint=codec_hint,
            data=audio_bytes if audio_bytes else None,
        )
        check_audio_payload_bounds(audio_bytes, max_bytes=MAX_VOICE_BYTES)
        return plugin.validate(audio_bytes, format_hint=format_hint)

    def _decode_and_normalize_sync(
        self,
        audio_bytes: bytes,
        mime_type: str | None,
        codec_hint: str | None,
        format_hint: AudioFormat | None,
        target_sample_rate_hz: int | None,
        target_channels: int | None,
    ) -> tuple[AudioInfo, PcmAudio]:
        plugin = self.codecs.resolve(
            mime_type=mime_type,
            codec_hint=codec_hint,
            data=audio_bytes if audio_bytes else None,
        )
        check_audio_payload_bounds(audio_bytes, max_bytes=MAX_VOICE_BYTES)
        info = plugin.validate(audio_bytes, format_hint=format_hint)
        pcm = plugin.decode(audio_bytes, format_hint=format_hint)

        raw_pcm = pcm.pcm_bytes
        cur_sr = pcm.sample_rate_hz
        cur_ch = pcm.channels

        if target_channels is not None and target_channels != cur_ch:
            raw_pcm = remix_channels_pcm16le(raw_pcm, cur_ch, target_channels)
            cur_ch = target_channels
        if target_sample_rate_hz is not None and target_sample_rate_hz != cur_sr:
            raw_pcm = resample_pcm16le(raw_pcm, cur_sr, target_sample_rate_hz, cur_ch)
            cur_sr = target_sample_rate_hz

        normalized = PcmAudio(
            pcm_bytes=raw_pcm,
            sample_rate_hz=cur_sr,
            channels=cur_ch,
            sample_width_bytes=2,
            source_codec=pcm.source_codec,
            metadata=pcm.metadata,
        )
        return info, normalized

    async def decode_audio(
        self,
        audio_bytes: bytes,
        mime_type: str | None = None,
        *,
        codec_hint: str | None = None,
        format_hint: AudioFormat | None = None,
        target_sample_rate_hz: int | None = None,
        target_channels: int | None = None,
    ) -> PcmAudio:
        """校验并解码任意受支持音频为标准 PCM16LE（大载荷自动卸载至线程池）。"""
        _, pcm = await run_offloaded(
            self._decode_and_normalize_sync,
            audio_bytes,
            mime_type,
            codec_hint,
            format_hint,
            target_sample_rate_hz,
            target_channels,
            payload_size=len(audio_bytes),
        )
        return pcm

    async def encode_audio(
        self,
        pcm: PcmAudio,
        target_format: str,
        *,
        format_hint: AudioFormat | None = None,
    ) -> bytes:
        """将标准 PCM16LE 编码或封装为目标音频格式（大载荷自动卸载至线程池）。"""
        plugin = self.codecs.get(target_format)
        return await run_offloaded(
            plugin.encode,
            pcm,
            format_hint=format_hint,
            payload_size=len(pcm.pcm_bytes),
        )

    async def transcribe(
        self,
        audio_bytes: bytes,
        mime_type: str | None = None,
        *,
        codec_hint: str | None = None,
        format_hint: AudioFormat | None = None,
        engine_id: str | None = None,
        language: str | None = None,
    ) -> TranscriptResult:
        """完整 STT 管线：格式与体积拦截 -> 按需解码校验 -> 调度激活 STT 引擎。"""
        engine = self.engines.get_stt(engine_id)
        if isinstance(engine, HttpSttEngine):
            info = await run_offloaded(
                self.validate_audio,
                audio_bytes,
                mime_type,
                codec_hint=codec_hint,
                format_hint=format_hint,
                payload_size=len(audio_bytes),
            )
            if info.codec == "sbc":
                info, pcm = await run_offloaded(
                    self._decode_and_normalize_sync,
                    audio_bytes,
                    mime_type,
                    codec_hint,
                    format_hint,
                    None,
                    None,
                    payload_size=len(audio_bytes),
                )
            else:
                pcm = PcmAudio(
                    pcm_bytes=b"",
                    sample_rate_hz=info.sample_rate_hz,
                    channels=info.channels,
                    sample_width_bytes=2,
                    source_codec=info.codec,
                    metadata={
                        "sha256": info.sha256,
                        "skipped_decode": True,
                        "original_duration_ms": info.duration_ms,
                    },
                )
        else:
            info, pcm = await run_offloaded(
                self._decode_and_normalize_sync,
                audio_bytes,
                mime_type,
                codec_hint,
                format_hint,
                None,
                None,
                payload_size=len(audio_bytes),
            )

        effective_mime = mime_type.split(";")[0].strip().lower() if mime_type else info.mime_type
        return await engine.transcribe(
            audio_bytes=audio_bytes,
            mime_type=effective_mime,
            pcm=pcm,
            audio_info=info,
            language=language,
        )

    async def synthesize(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        output_format: str = "wav",
        sample_rate_hz: int = 16000,
        engine_id: str | None = None,
    ) -> SynthesizedAudio:
        """完整 TTS 管线：16384 B 长度预检 -> 控制字符清洗 -> 调度激活 TTS 引擎。"""
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        target_codec_id, target_mime = normalize_output_format(output_format)
        validation = sanitize_tts_text(text)
        engine = self.engines.get_tts(engine_id)
        if isinstance(engine, HttpTtsEngine) and target_codec_id in _FRAME_ENCODED_TTS_FORMATS:
            # 先确认本地具备真实目标编码插件，严禁无编码能力时伪造音频
            self.codecs.get(target_codec_id)
            remote_audio = await engine.synthesize(
                validation=validation,
                output_format="wav",
                sample_rate_hz=sample_rate_hz,
                voice_id=voice_id,
            )
            pcm = await self.decode_audio(
                remote_audio.audio_bytes,
                mime_type=remote_audio.mime_type,
                target_sample_rate_hz=sample_rate_hz,
                target_channels=1,
            )
            encoded_bytes = await self.encode_audio(
                pcm,
                target_codec_id,
                format_hint=AudioFormat(
                    codec=target_codec_id,
                    sample_rate_hz=sample_rate_hz,
                    channels=1,
                ),
            )
            if not encoded_bytes:
                raise MediaPipelineError(
                    MediaErrorCode.MEDIA_BACKEND_ERROR,
                    f"本地编码器转换 {target_codec_id} 返回空字节",
                )
            if len(encoded_bytes) > MAX_TTS_STREAM_BYTES:
                raise MediaPipelineError(
                    MediaErrorCode.PAYLOAD_TOO_LARGE,
                    f"转换后 TTS 音频超过 {MAX_TTS_STREAM_BYTES} 字节上限",
                )
            return SynthesizedAudio(
                audio_bytes=encoded_bytes,
                mime_type=target_mime,
                codec=target_codec_id,
                engine_id=remote_audio.engine_id,
                voice_id=voice_id,
                sample_rate_hz=sample_rate_hz,
                duration_ms=remote_audio.duration_ms,
                text_sha256=remote_audio.text_sha256,
                sanitized_text=remote_audio.sanitized_text,
                sanitized_text_bytes=remote_audio.sanitized_text_bytes,
            )

        return await engine.synthesize(
            validation=validation,
            output_format=output_format,
            sample_rate_hz=sample_rate_hz,
            voice_id=voice_id,
        )

    async def stream_synthesize(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        output_format: str = "mp3",
        sample_rate_hz: int = 24000,
        engine_id: str | None = None,
        chunk_size: int = DEFAULT_STREAM_CHUNK_BYTES,
    ) -> AsyncIterator[bytes]:
        """流式 TTS 异步生成器，前置安全清洗与 8 MiB 流上限防护。"""
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, _ = normalize_output_format(output_format)
        validation = sanitize_tts_text(text)
        engine = self.engines.get_tts(engine_id)

        if isinstance(engine, HttpTtsEngine) and codec_id not in _FRAME_ENCODED_TTS_FORMATS:
            async for piece in engine.stream_synthesize(
                validation=validation,
                output_format=output_format,
                sample_rate_hz=sample_rate_hz,
                voice_id=voice_id,
            ):
                yield piece
            return

        if isinstance(engine, HttpTtsEngine):
            synthesized = await self.synthesize(
                text,
                voice_id=voice_id,
                output_format=output_format,
                sample_rate_hz=sample_rate_hz,
                engine_id=engine_id,
            )
        else:
            synthesized = await engine.synthesize(
                validation=validation,
                output_format=output_format,
                sample_rate_hz=sample_rate_hz,
                voice_id=voice_id,
            )
        data = synthesized.audio_bytes
        if len(data) > MAX_TTS_STREAM_BYTES:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"TTS 流超过 {MAX_TTS_STREAM_BYTES} 字节上限",
            )
        step = max(1, chunk_size)
        for idx in range(0, len(data), step):
            yield data[idx : idx + step]

    async def synthesize_to_store(
        self,
        message_id: str,
        text: str,
        *,
        voice_id: str | None = None,
        output_format: str = "mp3",
        sample_rate_hz: int = 24000,
        session_id: str | None = None,
        turn_id: str | None = None,
        engine_id: str | None = None,
        wait_for_completion: bool = False,
    ) -> str:
        """后台流式合成并注册至 TtsStreamStore，供 /api/voice/tts-stream 消费或即时打断。"""
        sample_rate_hz = validate_sample_rate_hz(sample_rate_hz)
        codec_id, mime_type = normalize_output_format(output_format)
        validation = sanitize_tts_text(text)
        engine = self.engines.get_tts(engine_id)

        entry = self.tts_store.register_stream(
            message_id,
            mime_type=mime_type,
            codec=codec_id,
            engine_id=engine.engine_id,
            session_id=session_id,
            turn_id=turn_id,
        )

        async def _producer() -> None:
            try:
                if isinstance(engine, HttpTtsEngine) and codec_id not in _FRAME_ENCODED_TTS_FORMATS:
                    async for chunk in engine.stream_synthesize(
                        validation=validation,
                        output_format=output_format,
                        sample_rate_hz=sample_rate_hz,
                        voice_id=voice_id,
                    ):
                        await self.tts_store.append_chunk(entry, chunk)
                else:
                    if isinstance(engine, HttpTtsEngine):
                        synthesized = await self.synthesize(
                            text,
                            voice_id=voice_id,
                            output_format=output_format,
                            sample_rate_hz=sample_rate_hz,
                            engine_id=engine_id,
                        )
                    else:
                        synthesized = await engine.synthesize(
                            validation=validation,
                            output_format=output_format,
                            sample_rate_hz=sample_rate_hz,
                            voice_id=voice_id,
                        )
                    data = synthesized.audio_bytes
                    for idx in range(0, len(data), DEFAULT_STREAM_CHUNK_BYTES):
                        await self.tts_store.append_chunk(
                            entry, data[idx : idx + DEFAULT_STREAM_CHUNK_BYTES]
                        )
                await self.tts_store.mark_completed(entry)
            except MediaPipelineError as exc:
                await self.tts_store.mark_failed(entry, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await self.tts_store.mark_failed(
                    entry,
                    MediaPipelineError(
                        MediaErrorCode.MEDIA_BACKEND_ERROR,
                        f"后台 TTS 流合成异常: {exc}",
                    ),
                )

        task = asyncio.create_task(_producer())
        entry.producer_task = task
        if wait_for_completion:
            await task
        return entry.message_id

    async def interrupt_playback(
        self,
        *,
        message_id: str | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> int:
        """毫秒级打断播放并立即清空 TtsStreamStore 中匹配条目。"""
        return await self.tts_store.interrupt(
            message_id=message_id,
            session_id=session_id,
            turn_id=turn_id,
        )

    def stage_media_bytes(
        self,
        data: bytes,
        *,
        mime_type: str,
        max_bytes: int = MAX_STAGED_IMAGE_BYTES,
    ) -> tuple[str, str]:
        """将合规媒体字节写入受控 SHA-256 内存暂存区，返回 (sha256, hub-media://<sha256>)。"""
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise MediaPipelineError(
                MediaErrorCode.EMPTY_AUDIO_PAYLOAD,
                "受控暂存媒体字节不能为空",
            )
        raw = bytes(data)
        if len(raw) > max_bytes:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"媒体字节大小 ({len(raw)} 字节) 超过上限 ({max_bytes} 字节)",
            )
        digest = hashlib.sha256(raw).hexdigest()
        clean_mime = str(mime_type or "application/octet-stream").strip().lower()
        with self._blob_lock:
            existing = self._staged_blobs.get(digest)
            if existing is not None:
                self._staged_blobs.move_to_end(digest)
            else:
                while (
                    self._staged_blobs
                    and self._staged_total_bytes + len(raw) > MAX_STAGED_TOTAL_BYTES
                ):
                    _, (_, evicted_bytes) = self._staged_blobs.popitem(last=False)
                    self._staged_total_bytes = max(
                        0, self._staged_total_bytes - len(evicted_bytes)
                    )
                self._staged_blobs[digest] = (clean_mime, raw)
                self._staged_total_bytes += len(raw)
        return digest, f"{HUB_MEDIA_URI_PREFIX}{digest}"

    def resolve_staged_media(
        self,
        item: Any,
        *,
        max_bytes: int = MAX_STAGED_IMAGE_BYTES,
    ) -> bytes:
        """仅按 SHA-256 与 hub-media:// 短标识解析受控媒体暂存字节，严禁路径访问。"""
        if isinstance(item, Mapping):
            ref_uri = item.get("ref_uri")
            raw_sha = item.get("sha256")
        else:
            ref_uri = getattr(item, "ref_uri", None)
            raw_sha = getattr(item, "sha256", None)

        digest: str | None = None
        if isinstance(ref_uri, str) and ref_uri.strip():
            match = _HUB_MEDIA_URI_RE.fullmatch(ref_uri.strip())
            if match is None:
                raise MediaPipelineError(
                    MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    "受控媒体解析器仅允许解析 hub-media://<sha256> 标识",
                )
            digest = match.group(1)

        if isinstance(raw_sha, str) and raw_sha.strip():
            clean_sha = raw_sha.strip().lower()
            if _SHA256_HEX_RE.fullmatch(clean_sha) is None:
                raise MediaPipelineError(
                    MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    "媒体摘要 sha256 格式非法",
                )
            if digest is not None and digest != clean_sha:
                raise MediaPipelineError(
                    MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    "媒体 ref_uri 与 sha256 不一致",
                )
            digest = clean_sha

        if digest is None:
            raise MediaPipelineError(
                MediaErrorCode.TTS_MESSAGE_NOT_FOUND,
                "缺少合法的受控媒体 sha256 标识",
            )

        with self._blob_lock:
            entry = self._staged_blobs.get(digest)
            if entry is not None:
                self._staged_blobs.move_to_end(digest)
        if entry is None:
            raise MediaPipelineError(
                MediaErrorCode.TTS_MESSAGE_NOT_FOUND,
                f"受控媒体暂存区未找到摘要 {digest}",
            )
        staged_mime, raw_bytes = entry
        effective_max_bytes = max_bytes
        if effective_max_bytes > MAX_STAGED_IMAGE_BYTES:
            # 底层防绕过校验：仅当暂存区入库真实 MIME 为 text/plain 时才允许放行至 4 MiB
            norm_staged_mime = str(staged_mime or "").split(";", 1)[0].strip().lower()
            if norm_staged_mime != "text/plain":
                effective_max_bytes = MAX_STAGED_IMAGE_BYTES
        if len(raw_bytes) > effective_max_bytes:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"受控媒体字节大小 ({len(raw_bytes)} 字节) 超过上限 ({effective_max_bytes} 字节)",
            )
        if hashlib.sha256(raw_bytes).hexdigest() != digest:
            raise MediaPipelineError(
                MediaErrorCode.MEDIA_BACKEND_ERROR,
                "受控媒体暂存摘要校验失败",
            )
        return raw_bytes

    async def reconfigure(
        self,
        new_config: MediaConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """热重建并原子切换媒体配置与 STT/TTS 引擎注册表（保留受控暂存与播放流缓存）。"""
        new_codecs = CodecRegistry(
            strict_sbc_crc=new_config.strict_sbc_crc,
            strict_opus_dtx=new_config.strict_opus_dtx,
        )
        new_engines = EngineRegistry.from_media_config(
            new_config,
            codecs=new_codecs,
            http_client=http_client,
        )
        old_engines = self.engines
        self.config = new_config
        self.codecs = new_codecs
        self.engines = new_engines
        try:
            await old_engines.aclose()
        except Exception:  # noqa: BLE001
            pass

    def describe_capabilities(self) -> dict[str, Any]:
        """只读探测当前宿主机开源语音组件就绪度与激活引擎状态（零外网副作用）。"""
        import importlib.util
        import platform
        import shutil

        from botbod_hub.media.providers import find_ffmpeg_binary

        ffmpeg_path = find_ffmpeg_binary()
        faster_whisper_ok = importlib.util.find_spec("faster_whisper") is not None
        edge_tts_ok = importlib.util.find_spec("edge_tts") is not None

        local_tts_backend = ""
        if shutil.which("piper"):
            local_tts_backend = "piper"
        elif platform.system() == "Darwin" and shutil.which("say"):
            local_tts_backend = "macos-say"
        elif shutil.which("espeak-ng"):
            local_tts_backend = "espeak-ng"
        elif shutil.which("espeak"):
            local_tts_backend = "espeak"

        return {
            "active_stt_engine": self.engines.active_stt_id,
            "active_tts_engine": self.engines.active_tts_id,
            "registered_stt_engines": list(self.engines.list_stt_engines()),
            "registered_tts_engines": list(self.engines.list_tts_engines()),
            "faster_whisper_installed": faster_whisper_ok,
            "edge_tts_installed": edge_tts_ok,
            "ffmpeg_available": bool(ffmpeg_path),
            "ffmpeg_path": ffmpeg_path or "",
            "system_tts_available": bool(local_tts_backend),
            "system_local_tts_backend": local_tts_backend,
            "auto_tts_on_bot_reply": bool(self.config.auto_tts_on_bot_reply),
        }

    async def aclose(self) -> None:
        """释放管线持有的引擎连接池与受控媒体暂存资源。"""
        with self._blob_lock:
            self._staged_blobs.clear()
            self._staged_total_bytes = 0
        await self.engines.aclose()
