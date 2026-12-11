"""BotBod 媒体 HTTP FastAPI 路由工厂（供 M3 app.py 挂载及端到端契约对齐）。"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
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
from botbod_hub.provisioning.service import ProvisioningAuthError, extract_bearer_token

_STAGED_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _error_response(exc: MediaPipelineError) -> JSONResponse:
    return JSONResponse(exc.to_error_dict(), status_code=exc.http_status)


def _parse_int_sample_rate(raw: Any, *, field_label: str) -> int:
    """严格解析非布尔整数采样率（拒绝 bool/list/dict/float/空字符串等非法入参）。"""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_label} 必须为非布尔整数: {raw!r}")
    return raw


def create_media_router(
    pipeline: MediaPipeline,
    *,
    token_service: Any | None = None,
    ledger: Any | None = None,
) -> APIRouter:
    """构建标准媒体 HTTP 路由：STT、TTS、原声流与受控拉图端点。"""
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

    def _audit_staged_access(
        *,
        node_id: str | None,
        sha256: str,
        final: str,
        reason: str,
    ) -> None:
        if ledger is None:
            return
        with contextlib.suppress(Exception):
            ledger.append(
                command="media.staged.download",
                params={
                    "node_id": node_id,
                    "sha256": sha256[:16] if sha256 else "",
                },
                layer1="allow" if final == "allow" else "block",
                layer2="allow" if final == "allow" else "block",
                final=final,
                reason=reason,
            )

    @router.get("/v1/media/staged/{sha256}")
    async def get_staged_media(
        sha256: str,
        request: Request,
        tok: str = Query(default=""),
    ) -> Response:
        """面向物理终端的受控暂存媒体下载端点：设备 Bearer + 60 秒一次性 HMAC 票据。"""
        # 严格校验 sha256 路径参数必须为 64 位小写十六进制，拒绝大小写或空白洗白
        raw_sha = str(sha256 or "")
        safe_sha_log = raw_sha.strip().lower()[:64]
        if token_service is None:
            _audit_staged_access(
                node_id=None,
                sha256=safe_sha_log,
                final="block",
                reason="设备鉴权服务未挂载，拒绝访问受控暂存媒体",
            )
            return JSONResponse(
                {"error": {"code": "UNAUTHORIZED", "message": "设备身份鉴权服务未就绪"}},
                status_code=401,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        bearer = extract_bearer_token(request.headers.get("authorization"))
        try:
            caller_node_id = str(token_service.verify_access_token(bearer))
        except ProvisioningAuthError:
            _audit_staged_access(
                node_id=None,
                sha256=safe_sha_log,
                final="block",
                reason="受控暂存媒体下载设备 Bearer 鉴权失败",
            )
            return JSONResponse(
                {"error": {"code": "UNAUTHORIZED", "message": "设备访问令牌无效或已失效"}},
                status_code=401,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        except Exception:  # noqa: BLE001
            _audit_staged_access(
                node_id=None,
                sha256=safe_sha_log,
                final="block",
                reason="受控暂存媒体下载设备鉴权异常",
            )
            return JSONResponse(
                {"error": {"code": "UNAUTHORIZED", "message": "设备访问令牌校验失败"}},
                status_code=401,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        if _STAGED_SHA256_RE.fullmatch(raw_sha) is None:
            _audit_staged_access(
                node_id=caller_node_id,
                sha256=safe_sha_log,
                final="block",
                reason="受控暂存媒体 sha256 路径参数格式非法（仅允许 64 位小写十六进制）",
            )
            return JSONResponse(
                {
                    "error": {
                        "code": "INVALID_SHA256",
                        "message": "媒体摘要路径参数必须为 64 位小写十六进制",
                    }
                },
                status_code=400,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        try:
            mime_type, raw_bytes = pipeline.consume_staged_download_ticket(
                caller_node_id=caller_node_id,
                sha256=raw_sha,
                tok=tok,
            )
        except MediaPipelineError as exc:
            status = exc.http_status if exc.http_status in (400, 401, 403, 404, 500) else 403
            _audit_staged_access(
                node_id=caller_node_id,
                sha256=raw_sha,
                final="block",
                reason=f"受控暂存媒体一次性票据校验被拒 (HTTP {status})",
            )
            return JSONResponse(
                {"error": {"code": str(exc.code), "message": exc.message}},
                status_code=status,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        _audit_staged_access(
            node_id=caller_node_id,
            sha256=raw_sha,
            final="allow",
            reason=f"设备成功拉取受控暂存媒体 ({len(raw_bytes)} 字节)",
        )
        return Response(
            content=raw_bytes,
            media_type=mime_type,
            status_code=200,
            headers={
                "Content-Length": str(len(raw_bytes)),
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router
