"""本地确定性 STT/TTS 仿真服务桩与纯内存无害音频波形工具。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import math
import socket
import struct
import wave
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

MAX_VOICE_BYTES = 2 * 1024 * 1024
MAX_TTS_TEXT_BYTES = 16384

# 确定性频率 -> 识别文本映射表（避免依赖任何第三方语音模型）
DEFAULT_FREQ_PHRASE_MAP: tuple[tuple[float, str], ...] = (
    (440.0, "发送周报邮件"),
    (523.0, "查询今日待办"),
    (659.0, "归档报销发票"),
    (784.0, "读取环境传感器"),
)

PHRASE_FREQ_PRESETS: dict[str, float] = {
    "weekly_report": 440.0,
    "daily_todo": 523.0,
    "archive_invoice": 659.0,
    "read_sensors": 784.0,
}


def synthesize_pcm16(
    *,
    duration_ms: int = 200,
    sample_rate: int = 16000,
    freq_hz: float = 440.0,
    amplitude: int = 8000,
) -> bytes:
    """在纯内存中合成合法的 16-bit 小端单声道正弦波 PCM16 帧。"""
    sample_count = max(1, (sample_rate * duration_ms) // 1000)
    clamped_amp = max(0, min(32767, amplitude))
    samples = [
        int(clamped_amp * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate))
        for idx in range(sample_count)
    ]
    return struct.pack(f"<{sample_count}h", *samples)


def synthesize_silence_pcm16(*, duration_ms: int = 200, sample_rate: int = 16000) -> bytes:
    """在纯内存中合成全零静音 PCM16 帧。"""
    sample_count = max(1, (sample_rate * duration_ms) // 1000)
    return b"\x00\x00" * sample_count


def pcm16_to_wav(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> bytes:
    """将 PCM16 小端裸流封装为标准 44 字节 RIFF/WAVE 容器字节流。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def synthesize_wav_for_phrase(
    phrase_key: str,
    *,
    duration_ms: int = 200,
    sample_rate: int = 16000,
) -> bytes:
    """根据预设语义标识生成可被确定性 STT 桩准确识别的无害 WAV 音频样本。"""
    freq = PHRASE_FREQ_PRESETS.get(phrase_key, 440.0)
    pcm = synthesize_pcm16(duration_ms=duration_ms, sample_rate=sample_rate, freq_hz=freq)
    return pcm16_to_wav(pcm, sample_rate=sample_rate, channels=1)


def synthesize_minimal_mp3_frame() -> bytes:
    """生成合法 MPEG-1 Layer III 128kbps 44.1kHz 417 字节标准静音测试帧。"""
    # 帧头 0xFF 0xFB 0x90 0x00：MPEG1 + Layer III + 无 CRC + 128kbps + 44100Hz + 无填充
    header = b"\xff\xfb\x90\x00"
    payload = b"\x00" * (417 - len(header))
    return header + payload


def sanitize_tts_text(text: str) -> str:
    """剥离 ASCII 控制字符（保留常见换行与制表符外全部清除，测试规范严格剔除 C0/DEL）。"""
    return "".join(ch for ch in text if ord(ch) >= 0x20 and ord(ch) != 0x7F)


def detect_dominant_freq_pcm16(pcm_bytes: bytes, *, sample_rate: int = 16000) -> float:
    """使用纯标准库零交叉计数估算 PCM16 单声道波形主频（Hz）。"""
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 4:
        return 0.0
    sample_count = usable_len // 2
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes[:usable_len])
    if not any(samples):
        return 0.0
    crossings = 0
    prev = samples[0]
    for cur in samples[1:]:
        if (prev < 0 <= cur) or (prev >= 0 > cur):
            crossings += 1
        prev = cur
    duration_s = sample_count / float(sample_rate)
    if duration_s <= 0:
        return 0.0
    return (crossings / 2.0) / duration_s


def _extract_pcm_from_wav(raw_wav: bytes) -> tuple[bytes, int]:
    """严格校验并提取 WAV 中的 PCM 数据与采样率，破坏或截断头部时抛出 ValueError。"""
    if len(raw_wav) < 44 or raw_wav[:4] != b"RIFF" or raw_wav[8:12] != b"WAVE":
        raise ValueError("invalid_wav_header")
    try:
        with wave.open(io.BytesIO(raw_wav), "rb") as wf:
            sample_rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
            return frames, sample_rate
    except Exception as exc:  # noqa: BLE001
        raise ValueError("corrupted_wav_payload") from exc


class _NoSignalUvicornServer(uvicorn.Server):
    """嵌入式 Uvicorn 服务器，禁用全局信号处理器以支持并行实例。"""

    def install_signal_handlers(self) -> None:
        return None


class DeterministicMediaStubServer:
    """本地确定性 STT 与 TTS HTTP 仿真服务桩。"""

    def __init__(self, *, engine_id: str = "e2e-deterministic-media-v1") -> None:
        self.engine_id = engine_id
        self._app = FastAPI()
        self._sock: socket.socket | None = None
        self._server: _NoSignalUvicornServer | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self.host = "127.0.0.1"
        self.port = 0
        self.stt_rules_by_sha256: dict[str, str] = {}
        self.stt_requests: list[dict[str, Any]] = []
        self.tts_requests: list[dict[str, Any]] = []
        self._register_routes()

    @property
    def base_url(self) -> str:
        """返回媒体仿真桩服务地址。"""
        if self.port <= 0:
            raise RuntimeError("媒体仿真桩尚未启动")
        return f"http://{self.host}:{self.port}"

    def register_stt_rule(self, audio_bytes: bytes, text: str) -> str:
        """按字节摘要注册确定性 STT 返回文本规则。"""
        digest = hashlib.sha256(audio_bytes).hexdigest()
        self.stt_rules_by_sha256[digest] = text
        return digest

    def reset(self) -> None:
        """重置请求轨迹与自定义映射规则。"""
        self.stt_rules_by_sha256.clear()
        self.stt_requests.clear()
        self.tts_requests.clear()

    def _resolve_stt_text(
        self,
        raw_audio: bytes,
        content_type: str,
        sample_rate_hint: int = 16000,
    ) -> tuple[str, int]:
        digest = hashlib.sha256(raw_audio).hexdigest()
        if digest in self.stt_rules_by_sha256:
            return self.stt_rules_by_sha256[digest], sample_rate_hint

        pcm = raw_audio
        sr = sample_rate_hint
        if "wav" in content_type or raw_audio[:4] == b"RIFF":
            pcm, sr = _extract_pcm_from_wav(raw_audio)

        if not pcm or not any(pcm):
            return "", sr

        freq = detect_dominant_freq_pcm16(pcm, sample_rate=sr)
        if freq <= 0.0:
            return "", sr

        best_freq, best_text = min(
            DEFAULT_FREQ_PHRASE_MAP,
            key=lambda item: abs(item[0] - freq),
        )
        if abs(best_freq - freq) <= 40.0:
            return best_text, sr
        return f"确定性语音转写({int(round(freq))}Hz)", sr

    def _register_routes(self) -> None:
        @self._app.get("/healthz")
        async def healthz() -> JSONResponse:
            return JSONResponse({"ok": True, "engine": self.engine_id})

        @self._app.post("/stt/transcribe")
        async def stt_transcribe(request: Request) -> JSONResponse:
            ctype = request.headers.get("content-type", "audio/wav").split(";")[0].strip().lower()
            allowed_types = {
                "",
                "audio/wav",
                "audio/x-wav",
                "audio/pcm",
                "audio/opus",
                "audio/mpeg",
                "application/octet-stream",
                "application/json",
            }
            if ctype not in allowed_types:
                return JSONResponse(
                    {"error": "UNSUPPORTED_MEDIA_TYPE", "content_type": ctype},
                    status_code=415,
                )

            sample_rate_hint = int(request.query_params.get("sample_rate", "16000"))
            raw_audio = await request.body()
            if ctype == "application/json":
                try:
                    data = json_load_bytes(raw_audio)
                    raw_audio = base64.b64decode(data.get("audio_b64", ""))
                    ctype = str(data.get("mime_type", "audio/wav")).lower()
                    sample_rate_hint = int(data.get("sample_rate", sample_rate_hint))
                except Exception:  # noqa: BLE001
                    return JSONResponse({"error": "INVALID_AUDIO_PAYLOAD"}, status_code=400)

            if len(raw_audio) == 0:
                return JSONResponse({"error": "EMPTY_AUDIO_PAYLOAD"}, status_code=400)
            if len(raw_audio) > MAX_VOICE_BYTES:
                return JSONResponse({"error": "PAYLOAD_TOO_LARGE"}, status_code=413)

            if ctype in {"audio/wav", "audio/x-wav"} and not raw_audio.startswith(b"RIFF"):
                return JSONResponse({"error": "INVALID_AUDIO_PAYLOAD"}, status_code=400)

            try:
                text, sr = self._resolve_stt_text(raw_audio, ctype, sample_rate_hint)
            except ValueError:
                return JSONResponse({"error": "INVALID_AUDIO_PAYLOAD"}, status_code=400)

            self.stt_requests.append(
                {
                    "bytes": len(raw_audio),
                    "content_type": ctype,
                    "sample_rate": sr,
                    "text": text,
                }
            )
            return JSONResponse(
                {
                    "text": text,
                    "engine": self.engine_id,
                    "sample_rate": sr,
                    "confidence": 0.99 if text else 0.0,
                }
            )

        @self._app.post("/tts/synthesize")
        async def tts_synthesize(request: Request) -> Response:
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                return JSONResponse({"error": "INVALID_JSON"}, status_code=400)

            raw_text = str(body.get("text", ""))
            if len(raw_text.encode("utf-8")) > MAX_TTS_TEXT_BYTES:
                return JSONResponse({"error": "TTS_TEXT_TOO_LONG"}, status_code=422)

            cleaned_text = sanitize_tts_text(raw_text)
            fmt = str(body.get("format", "wav")).lower()
            sample_rate = int(body.get("sample_rate", 16000))
            if fmt not in {"wav", "mp3", "pcm16"}:
                return JSONResponse({"error": "UNSUPPORTED_MEDIA_TYPE"}, status_code=415)

            self.tts_requests.append(
                {
                    "raw_text": raw_text,
                    "cleaned_text": cleaned_text,
                    "format": fmt,
                    "sample_rate": sample_rate,
                }
            )
            pcm = synthesize_pcm16(duration_ms=100, sample_rate=sample_rate, freq_hz=440.0)
            if fmt == "pcm16":
                payload = pcm
                media_type = "audio/pcm"
            elif fmt == "mp3":
                payload = synthesize_minimal_mp3_frame()
                media_type = "audio/mpeg"
            else:
                payload = pcm16_to_wav(pcm, sample_rate=sample_rate, channels=1)
                media_type = "audio/wav"

            return Response(
                content=payload,
                media_type=media_type,
                headers={
                    "X-TTS-Engine": self.engine_id,
                    "X-TTS-Sanitized-Text-Bytes": str(len(cleaned_text.encode("utf-8"))),
                },
            )

    async def start(self) -> None:
        """在 127.0.0.1 随机空闲端口启动媒体仿真桩。"""
        if self._serve_task is not None and not self._serve_task.done():
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, 0))
        sock.listen(128)
        sock.setblocking(False)
        self._sock = sock
        self.port = int(sock.getsockname()[1])
        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=self.port,
            log_level="error",
            lifespan="off",
        )
        server = _NoSignalUvicornServer(config)
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if self._serve_task.done():
                raise RuntimeError(f"媒体仿真桩启动失败: {self._serve_task.exception()}")
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        """优雅关闭媒体仿真桩服务并释放套接字。"""
        if self._server is not None:
            self._server.should_exit = True
        if self._serve_task is not None:
            try:
                await asyncio.wait_for(self._serve_task, timeout=5.0)
            except TimeoutError:
                self._serve_task.cancel()
                try:
                    await self._serve_task
                except asyncio.CancelledError:
                    pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._server = None
        self._serve_task = None
        self.port = 0

    async def __aenter__(self) -> DeterministicMediaStubServer:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()


def json_load_bytes(raw: bytes) -> dict[str, Any]:
    """解析 JSON 字节串的轻量辅助函数。"""
    import json

    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("json payload must be object")
    return parsed
