"""BotBod 媒体 HTTP FastAPI 路由工厂（供 M3 app.py 挂载及端到端契约对齐）。"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from botbod_hub.media.errors import (
    DEFAULT_STREAM_CHUNK_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import AudioFormat
from botbod_hub.media.pipeline import MediaPipeline


def _error_response(exc: MediaPipelineError) -> JSONResponse:
    return JSONResponse(exc.to_error_dict(), status_code=exc.http_status)


def _parse_int_sample_rate(raw: Any, *, field_label: str) -> int:
    """严格解析非布尔整数采样率（拒绝 bool/list/dict/float/空字符串等非法入参）。"""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_label} 必须为非布尔整数: {raw!r}")
    return raw


def create_media_router(pipeline: MediaPipeline) -> APIRouter:
    """构建标准媒体 HTTP 路由：/api/media/stt、/api/media/tts 与 /api/voice/tts-stream。"""
    router = APIRouter(tags=["media"])

    @router.post("/api/media/stt")
    async def post_media_stt(request: Request) -> Response:
        raw_ctype = request.headers.get("content-type", "")
        base_ctype = raw_ctype.split(";")[0].strip().lower()
        sample_rate_param = request.query_params.get("sample_rate")
        sample_rate_hint: int | None = None
        if sample_rate_param is not None:
            try:
                sample_rate_hint = int(sample_rate_param)
            except (TypeError, ValueError):
                return _error_response(
                    MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        f"sample_rate 查询参数必须为整数: {sample_rate_param!r}",
                    )
                )

        body = await request.body()
        mime_type: str | None = raw_ctype if raw_ctype.strip() else None
        audio_bytes = body

        if base_ctype == "application/json":
            try:
                parsed: Any = json.loads(body.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON 顶层必须为对象")
                audio_b64 = parsed.get("audio_b64", "")
                if not isinstance(audio_b64, str):
                    raise ValueError("audio_b64 必须为字符串")
                audio_bytes = base64.b64decode(audio_b64, validate=True)
                raw_mime = parsed.get("mime_type")
                if raw_mime is not None and not isinstance(raw_mime, str):
                    raise ValueError("mime_type 必须为字符串")
                cleaned_mime = raw_mime.strip() if isinstance(raw_mime, str) else ""
                mime_type = cleaned_mime if cleaned_mime else "audio/wav"
                if "sample_rate" in parsed and parsed["sample_rate"] is not None:
                    sample_rate_hint = _parse_int_sample_rate(
                        parsed["sample_rate"],
                        field_label="sample_rate",
                    )
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                binascii.Error,
                ValueError,
                TypeError,
            ) as exc:
                return _error_response(
                    MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        f"STT JSON/Base64 载荷解析失败: {exc}",
                    )
                )

        format_hint: AudioFormat | None = None
        if sample_rate_hint is not None:
            try:
                format_hint = AudioFormat(codec="pcm16le", sample_rate_hz=sample_rate_hint)
            except (ValidationError, ValueError, TypeError) as exc:
                return _error_response(
                    MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        f"sample_rate 超出有效范围: {exc}",
                    )
                )

        try:
            result = await pipeline.transcribe(
                audio_bytes,
                mime_type=mime_type,
                format_hint=format_hint,
            )
            return JSONResponse(result.to_http_dict(), status_code=200)
        except MediaPipelineError as exc:
            return _error_response(exc)
        except (ValidationError, TypeError, ValueError, ZeroDivisionError) as exc:
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"STT 入参校验失败: {exc}",
                )
            )

    @router.post("/api/media/tts")
    async def post_media_tts(request: Request) -> Response:
        try:
            raw_body = await request.body()
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_JSON,
                    f"TTS 请求体非合法 JSON: {exc}",
                )
            )

        if not isinstance(payload, dict):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_JSON,
                    "TTS 请求体顶层必须为 JSON 对象",
                )
            )

        raw_text = payload.get("text", "")
        raw_format = payload.get("format", "wav")
        raw_sample_rate = payload.get("sample_rate", 16000)
        voice_id = payload.get("voice_id")

        if not isinstance(raw_text, str):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_TTS_TEXT,
                    f"text 字段必须为字符串，实际类型: {type(raw_text).__name__}",
                )
            )

        if not isinstance(raw_format, str):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    "format 字段必须为字符串",
                )
            )

        if voice_id is not None and not isinstance(voice_id, str):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_JSON,
                    "voice_id 字段必须为字符串或 null",
                    http_status=422,
                )
            )

        if isinstance(raw_sample_rate, bool) or not isinstance(raw_sample_rate, int):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_JSON,
                    f"sample_rate 必须为非布尔整数: {raw_sample_rate!r}",
                    http_status=422,
                )
            )
        sample_rate = raw_sample_rate
        if not (8000 <= sample_rate <= 192000):
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"sample_rate 超出有效范围 [8000, 192000]: {sample_rate}",
                    http_status=422,
                )
            )

        try:
            synthesized = await pipeline.synthesize(
                raw_text,
                voice_id=voice_id,
                output_format=raw_format,
                sample_rate_hz=sample_rate,
            )
            return Response(
                content=synthesized.audio_bytes,
                media_type=synthesized.mime_type,
                headers={
                    "X-TTS-Engine": synthesized.engine_id,
                    "X-TTS-Sanitized-Text-Bytes": str(synthesized.sanitized_text_bytes),
                },
            )
        except MediaPipelineError as exc:
            return _error_response(exc)
        except (ValidationError, TypeError, ValueError, ZeroDivisionError) as exc:
            return _error_response(
                MediaPipelineError(
                    MediaErrorCode.INVALID_JSON,
                    f"TTS 参数校验失败: {exc}",
                    http_status=422,
                )
            )

    async def _handle_tts_stream(message_id: str) -> Response:
        try:
            entry = pipeline.tts_store.get_entry(message_id)
        except MediaPipelineError as exc:
            return _error_response(exc)

        return StreamingResponse(
            pipeline.tts_store.stream_chunks(
                message_id,
                chunk_size=DEFAULT_STREAM_CHUNK_BYTES,
            ),
            media_type=entry.mime_type,
            headers={"X-TTS-Engine": entry.engine_id},
        )

    @router.get("/api/voice/tts-stream")
    async def get_api_voice_tts_stream(
        message_id: str = Query(default=""),
    ) -> Response:
        return await _handle_tts_stream(message_id)

    @router.get("/voice/tts-stream")
    async def get_voice_tts_stream(
        message_id: str = Query(default=""),
    ) -> Response:
        return await _handle_tts_stream(message_id)

    return router
